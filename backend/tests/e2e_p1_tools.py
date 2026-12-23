"""端到端测试：验证 P1 工具集（plan_manage / ask_user / a2a_delegate_parallel / a2a_delegate_peer）。

运行方式（容器内）：
    docker exec -e PYTHONPATH=/srv/app agent-wokplat-api python tests/e2e_p1_tools.py
"""
from __future__ import annotations

import time

import httpx

from app.db import get_session_factory
from app.services import local_tool_service, p1_tools_service, tool_registry


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(f"[FAIL] {msg}")
    print(f"[PASS] {msg}")


def main() -> None:
    for _ in range(15):
        try:
            if httpx.get("http://127.0.0.1:8000/health", timeout=2).status_code == 200:
                break
        except Exception:
            time.sleep(1)

    tool_registry.init_builtin_tools()
    db = get_session_factory()()
    try:
        # 0. 本地工具市场与主 Agent 编目
        all_lt = {t["name"]: t for t in local_tool_service.list_all_local_tools(db)}
        orch_names = {t["name"] for t in tool_registry.list_tools_for_orchestrator(db)}
        for name in ("plan_manage", "ask_user", "a2a_delegate_parallel", "a2a_delegate_peer"):
            _assert(name in all_lt and all_lt[name]["enabled"], f"本地工具市场已注册并启用: {name}")
            _assert(name in orch_names, f"主 Agent 可调用工具包含: {name}")

        # 1. plan_manage 全生命周期（set → update → get → clear）
        tool_registry.set_active_session_context("orchestrator:e2e_p1_test")
        p_set = tool_registry.invoke(
            db, None, "plan_manage",
            {
                "action": "set",
                "title": "月度经营复盘",
                "steps": [
                    {"id": "1", "title": "汇总项目产值", "status": "in_progress"},
                    {"id": "2", "title": "核查风险项", "status": "pending"},
                    {"id": "3", "title": "生成复盘文档", "status": "pending"},
                ],
            },
        )
        ev1 = p1_tools_service.extract_plan_event(p_set)
        _assert(ev1 is not None and ev1["total"] == 3 and ev1["done"] == 0, f"T1 plan_manage set 成功:\n{p_set}")

        p_upd = tool_registry.invoke(
            db, None, "plan_manage",
            {"action": "update", "step_id": "1", "status": "done", "note": "已完成 12 个项目统计"},
        )
        ev2 = p1_tools_service.extract_plan_event(p_upd)
        _assert(ev2 is not None and ev2["done"] == 1, f"T1 plan_manage update 进度推进到 1/3")

        p_get = tool_registry.invoke(db, None, "plan_manage", {"action": "get"})
        _assert("已完成 12 个项目统计" in p_get and "进度 1/3" in p_get, "T1 plan_manage 持久化读取一致")

        p_clr = tool_registry.invoke(db, None, "plan_manage", {"action": "clear"})
        _assert("已清空" in p_clr, "T1 plan_manage clear 成功")

        # 2. ask_user（clarify 与 approval 两种模式）
        a1 = tool_registry.invoke(
            db, None, "ask_user",
            {
                "question": "请问本次报告需要导出哪种格式？",
                "options": ["Word (.docx)", "Excel (.xlsx)", "两者都要"],
                "kind": "clarify",
                "context": "当前数据包含明细表与总结段落",
            },
        )
        a1_ev = p1_tools_service.extract_ask_user_event(a1)
        _assert(a1_ev is not None and len(a1_ev["options"]) == 3 and a1_ev["kind"] == "clarify", f"T2 ask_user clarify 卡片负载正确")

        a2 = tool_registry.invoke(
            db, None, "ask_user",
            {"question": "确认向全员群发送本月审计通报吗？", "kind": "approval"},
        )
        a2_ev = p1_tools_service.extract_ask_user_event(a2)
        _assert(a2_ev is not None and a2_ev["options"] == ["确认执行", "取消"], "T2 ask_user approval 自动生成默认审批按钮")

        # 3. a2a_delegate_parallel（并行扇出 + 防自委托 + 独立 Session 安全并发）
        par_out = tool_registry.invoke(
            db, None, "a2a_delegate_parallel",
            {
                "tasks": [
                    {"agent_name": "__nonexistent_a__", "message": "task 1"},
                    {"agent_name": "__nonexistent_b__", "message": "task 2"},
                ],
                "max_workers": 2,
            },
        )
        _assert(
            "[a2a_delegate_parallel] 共 2 个子任务并行完成" in par_out
            and "__nonexistent_a__" in par_out
            and "__nonexistent_b__" in par_out,
            f"T3 a2a_delegate_parallel 并行扇出与顺序聚合正常:\n{par_out}",
        )

        # 4. a2a_delegate_peer（白名单查询与未登记拦截）
        peer_list = tool_registry.invoke(db, None, "a2a_delegate_peer", {"peer_name": "list"})
        _assert("外部 A2A Peer" in peer_list, f"T4 a2a_delegate_peer list 正常: {peer_list[:120]}")
        peer_bad = tool_registry.invoke(db, None, "a2a_delegate_peer", {"peer_name": "__unknown_peer__", "message": "hi"})
        _assert("[failed]" in peer_bad and "未登记" in peer_bad, "T4 a2a_delegate_peer 拦截未登记 Peer")

        # 5. 前端 /console 检查
        html = httpx.get("http://127.0.0.1:8000/console", timeout=5).text
        for marker in ("renderPlanCard", "renderAskUserCard", "replyAskUserOption", "plan-card", "ask-card"):
            _assert(marker in html, f"T5 /console 包含前端渲染组件: {marker}")

        print("\n=== ALL P1 TOOLS E2E TESTS PASSED ===")
    finally:
        db.close()


if __name__ == "__main__":
    main()
