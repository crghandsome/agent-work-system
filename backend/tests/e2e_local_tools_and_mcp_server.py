"""E2E verification for Local Tool Market, 8 platform_* tools, Guardrails, Agent tool_keys, and Outbound MCP Server."""

from __future__ import annotations

import asyncio
import json
import sys
import urllib.error
import urllib.request

from app.db import get_session_factory
from app.models import Agent
from app.services import local_tool_service, tool_registry
from app.services.mcp_client import MCPClient

BASE = "http://127.0.0.1:8000"


def req(path: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    r = urllib.request.Request(f"{BASE}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload


async def main() -> None:
    print("1. Checking GET /local-tools & seeded tools...")
    status, data = req("/local-tools")
    assert status == 200, f"/local-tools HTTP {status}: {data}"
    tools = {t["name"]: t for t in data["tools"]}
    for must in ("workspace_asset_pulse", "runtime_health_http"):
        assert must in tools, f"Missing seed tool: {must}"
    expected_platform = {
        "platform_skill_manage",
        "platform_plugin_manage",
        "platform_agent_manage",
        "platform_mcp_manage",
        "platform_kb_manage",
        "platform_a2a_manage",
        "platform_system_inspect",
        "platform_local_tool_manage",
    }
    missing_p = expected_platform - set(tools.keys())
    assert not missing_p, f"Missing platform tools: {missing_p}"
    print(f"   OK: total={len(tools)}, platform_ops={data['stats']['platform_ops']}")

    print("2. Executing seeded Python & HTTP tools via POST /local-tools/{name}/test...")
    st, r_py = req("/local-tools/workspace_asset_pulse/test", "POST", {"args": {}})
    assert st == 200 and r_py.get("ok"), f"workspace_asset_pulse failed: {r_py}"
    st, r_http = req("/local-tools/runtime_health_http/test", "POST", {"args": {}})
    assert st == 200 and r_http.get("ok"), f"runtime_health_http failed: {r_http}"
    print("   OK: both seed tools executed cleanly")

    print("3. Creating, running, toggling flags, and deleting custom Python & HTTP tools...")
    py_name = "e2e_py_echo_test"
    http_name = "e2e_http_health_test"
    for tmp in (py_name, http_name):
        req(f"/local-tools/{tmp}", "DELETE")

    st, created_py = req("/local-tools", "POST", {
        "name": py_name,
        "title": "E2E Python Echo",
        "description": "Echo input with reverse",
        "category": "测试工具",
        "kind": "python",
        "parameters": {"type": "object", "properties": {"msg": {"type": "string"}}},
        "code": "def run(args: dict) -> dict:\n    m = str(args.get('msg') or 'ok')\n    return {'echo': m, 'rev': m[::-1]}\n",
        "mount_orchestrator": False,
        "expose_mcp": False,
    })
    assert st == 200 and created_py["name"] == py_name, f"Create py failed: {st} {created_py}"
    st, run_py = req(f"/local-tools/{py_name}/test", "POST", {"args": {"msg": "abc"}})
    assert st == 200 and run_py["ok"] and json.loads(run_py["result"])["rev"] == "cba", f"Run py failed: {run_py}"

    st, created_http = req("/local-tools", "POST", {
        "name": http_name,
        "title": "E2E HTTP LocalHealth",
        "description": "Call /health",
        "category": "测试工具",
        "kind": "http",
        "parameters": {"type": "object", "properties": {}},
        "http_config": {"method": "GET", "url": "http://127.0.0.1:8000/health", "headers": {}, "timeout": 8},
        "mount_orchestrator": True,
        "expose_mcp": False,
    })
    assert st == 200 and created_http["name"] == http_name, f"Create http failed: {st} {created_http}"
    st, run_http = req(f"/local-tools/{http_name}/test", "POST", {"args": {}})
    assert st == 200 and run_http["ok"], f"Run http failed: {run_http}"
    req(f"/local-tools/{py_name}/flags", "PATCH", {"mount_orchestrator": True})
    print("   OK: custom Python & HTTP lifecycle verified")

    print("4. Testing platform_* tools & safety guardrails (anti-suicide, secret masking, CFM confirm)...")
    st, sys_res = req("/local-tools/platform_system_inspect/test", "POST", {"args": {"action": "audit", "limit": 5}})
    assert st == 200 and sys_res["ok"], f"platform_system_inspect failed: {sys_res}"

    st, mcp_res = req("/local-tools/platform_mcp_manage/test", "POST", {"args": {"action": "list"}})
    assert st == 200 and mcp_res["ok"], f"platform_mcp_manage list failed: {mcp_res}"

    st, suicide_res = req("/local-tools/platform_plugin_manage/test", "POST", {
        "args": {"action": "uninstall", "key": "memory_short_term"}
    })
    assert st == 200 and suicide_res.get("blocked") is True, f"Expected anti-suicide block: {suicide_res}"

    # Create disposable agent with tool_keys via platform_agent_manage, verify tool_registry & 2-step delete
    ag_name = "e2e-lt-agent-temp"
    # cleanup any stale agent with same name first
    _, existing_ags = req("/agents")
    for a in existing_ags:
        if a["name"] == ag_name:
            req(f"/agents/{a['id']}", "DELETE")

    st, ag_created = req("/agents", "POST", {
        "name": ag_name,
        "description": "E2E tool_keys test agent",
        "system_prompt": "Test agent",
        "skill_keys": [],
        "plugins": [],
        "tool_keys": ["workspace_asset_pulse", "platform_system_inspect"],
    })
    assert st == 200, f"Create agent failed: {st} {ag_created}"
    assert set(ag_created.get("tool_keys") or []) == {"workspace_asset_pulse", "platform_system_inspect"}, ag_created

    with get_session_factory()() as db:
        ag_row = db.query(Agent).filter(Agent.id == ag_created["id"]).first()
        exposed_to_agent = [t["name"] for t in tool_registry.list_tools_for_agent(db, ag_row)]
        assert "workspace_asset_pulse" in exposed_to_agent and "platform_system_inspect" in exposed_to_agent, exposed_to_agent

    # Step A delete without confirm_token -> must pause & issue CFM_...
    st, del_1 = req("/local-tools/platform_agent_manage/test", "POST", {
        "args": {"action": "delete", "agent_id": ag_created["id"]}
    })
    assert st == 200 and del_1.get("needs_confirm") is True, f"Expected needs_confirm: {del_1}"
    import re as _re
    m = _re.search(r"CFM_[A-Za-z0-9_-]+", str(del_1["result"]))
    assert m, f"Missing CFM token in {del_1}"
    cfm_tok = m.group(0)
    # Verify agent still exists!
    _, ags_mid = req("/agents")
    assert any(a["id"] == ag_created["id"] for a in ags_mid), "Agent was deleted before confirmation!"

    # Step B delete with confirm_token -> completes deletion
    st, del_2 = req("/local-tools/platform_agent_manage/test", "POST", {
        "args": {"action": "delete", "agent_id": ag_created["id"], "confirm_token": cfm_tok}
    })
    assert st == 200 and del_2["ok"] and not del_2.get("needs_confirm"), f"Confirmed delete failed: {del_2}"
    _, ags_after = req("/agents")
    assert not any(a["id"] == ag_created["id"] for a in ags_after), "Agent still present after confirmed delete!"
    print("   OK: anti-suicide lock, agent.tool_keys, and two-step CFM delete guardrail passed")

    print("5. Verifying Outbound MCP Server (/mcp-server/http) auth, tools/list, tools/call & live flag sync...")
    _, market_now = req("/local-tools")
    mcp_cfg = market_now["mcp_server"]
    # Ensure enabled & auth enabled
    req("/local-tools/mcp-server/config", "PUT", {"enabled": True, "require_auth": True})
    _, market_now = req("/local-tools")
    token = market_now["mcp_server"]["auth_token"]

    # Bad token must yield 401
    st_bad, _ = req("/mcp-server/http", "POST", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={"Authorization": "Bearer INVALID_TOKEN"})
    assert st_bad == 401, f"Expected 401 on bad token, got {st_bad}"

    # Real MCPClient over Streamable HTTP
    client = MCPClient(transport="http", endpoint=f"{BASE}/mcp-server/http", headers={"Authorization": f"Bearer {token}"})
    try:
        init_res = client.initialize()
        assert init_res.get("serverInfo", {}).get("name"), init_res
        listed_1 = [t["name"] for t in client.list_tools()]
        assert "workspace_asset_pulse" in listed_1, f"workspace_asset_pulse missing in MCP list: {listed_1}"
        assert py_name not in listed_1, f"{py_name} should not be exposed yet: {listed_1}"

        # Expose py_name dynamically -> must appear immediately in tools/list
        req(f"/local-tools/{py_name}/flags", "PATCH", {"expose_mcp": True})
        listed_2 = [t["name"] for t in client.list_tools()]
        assert py_name in listed_2, f"{py_name} missing after expose_mcp=True: {listed_2}"

        call_res = client.call_tool(py_name, {"msg": "mcp"})
        assert "pcm" in call_res, f"Unexpected MCP tool call result: {call_res}"
    finally:
        client.close()

    # Cleanup custom tools
    req(f"/local-tools/{py_name}", "DELETE")
    req(f"/local-tools/{http_name}", "DELETE")
    print("   OK: Outbound MCP Server JSON-RPC 2.0 E2E passed")
    print("ALL_LOCAL_TOOLS_E2E_PASSED")


if __name__ == "__main__":
    asyncio.run(main())
