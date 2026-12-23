"""端到端功能与安全测试：验证 P2 工具集（schedule_task / send_notification / sql_query / browser_action / vision_ocr）。

运行方式（容器内）：
    docker exec -e PYTHONPATH=/srv/app agent-wokplat-api python tests/e2e_p2_tools.py
"""
from __future__ import annotations

import io
import re
import time

import httpx
from PIL import Image

from app.db import get_session_factory
from app.services import local_tool_service, tool_registry


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(f"[FAIL] {msg}")
    print(f"[PASS] {msg}")


def main() -> None:
    for _ in range(20):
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
        for name in ("schedule_task", "send_notification", "sql_query", "browser_action", "vision_ocr"):
            _assert(name in all_lt and all_lt[name]["enabled"], f"本地工具市场已注册并启用: {name}")
            _assert(name in orch_names, f"主 Agent 可调用工具包含: {name}")

        # 1. schedule_task（创建 cron → 校验非法 cron → 列表 → 启停 → 删除）
        sc_bad = tool_registry.invoke(db, None, "schedule_task", {"action": "create", "name": "bad", "prompt": "hi", "cron": "* * *"})
        _assert("5 段" in sc_bad, "T1 schedule_task 拒绝非法 cron 表达式")

        sc_new = tool_registry.invoke(
            db, None, "schedule_task",
            {"action": "create", "name": "每周五项目风险周报", "prompt": "汇总风险项目", "cron": "0 17 * * 5", "notify_channel": "in_app"},
        )
        m_id = re.search(r"(sched_[a-f0-9]+)", sc_new)
        _assert(m_id is not None, f"T1 schedule_task 创建成功: {sc_new}")
        tid = m_id.group(1)

        sc_list = tool_registry.invoke(db, None, "schedule_task", {"action": "list"})
        _assert(tid in sc_list and "每周五项目风险周报" in sc_list, "T1 schedule_task list 正常")
        _assert(httpx.get("http://127.0.0.1:8000/schedules", timeout=5).status_code == 200, "T1 GET /schedules 正常")

        sc_tog = tool_registry.invoke(db, None, "schedule_task", {"action": "toggle", "task_id": tid, "enabled": False})
        _assert("停用" in sc_tog, "T1 schedule_task toggle 停用正常")

        sc_del = tool_registry.invoke(db, None, "schedule_task", {"action": "delete", "task_id": tid})
        _assert("已删除" in sc_del, "T1 schedule_task delete 清理成功")

        # 2. send_notification（白名单校验 + 隐私脱敏 + 站内收件箱）
        ch_out = tool_registry.invoke(db, None, "send_notification", {"action": "list_channels"})
        _assert("in_app" in ch_out, "T2 send_notification 列出白名单渠道")

        n_bad = tool_registry.invoke(db, None, "send_notification", {"action": "send", "channel": "untrusted_hook", "content": "hi"})
        _assert("不在白名单内" in n_bad, "T2 send_notification 拦截未登记渠道")

        n_ok = tool_registry.invoke(
            db, None, "send_notification",
            {"action": "send", "channel": "in_app", "title": "风险预警", "content": "联系人张工 13812345678，密钥 sk-abc123456789012345"},
        )
        _assert("已写入站内通知中心" in n_ok, f"T2 send_notification 站内发送成功: {n_ok}")
        inbox = httpx.get("http://127.0.0.1:8000/notifications", timeout=5).json().get("items") or []
        _assert(
            inbox and "[手机号已脱敏]" in inbox[0]["content"] and "13812345678" not in inbox[0]["content"] and "[密钥已脱敏]" in inbox[0]["content"],
            "T2 站内通知自动脱敏手机号与密钥",
        )

        # 3. sql_query（数据源列表 + Schema 自省 + 只读查询 + CSV 导出 + 写操作拦截）
        s_list = tool_registry.invoke(db, None, "sql_query", {"action": "list_sources"})
        _assert("demo_projects" in s_list, "T3 sql_query 列出预置演示库 demo_projects")

        s_schema = tool_registry.invoke(db, None, "sql_query", {"action": "schema", "source": "demo_projects"})
        _assert("projects" in s_schema and "milestones" in s_schema, "T3 sql_query schema 自省正常")

        s_q = tool_registry.invoke(
            db, None, "sql_query",
            {
                "action": "query",
                "source": "demo_projects",
                "sql": "SELECT region, COUNT(*) AS cnt, ROUND(SUM(budget_wan), 1) AS total_budget FROM projects GROUP BY region ORDER BY total_budget DESC",
                "export_csv": "region_summary.csv",
            },
        )
        _assert("华东" in s_q and "[交付文件] region_summary.csv|" in s_q, f"T3 sql_query 聚合查询与 CSV 交付成功:\n{s_q}")

        for bad_sql in (
            "DELETE FROM projects",
            "DROP TABLE projects",
            "UPDATE projects SET budget_wan = 0",
            "SELECT * FROM projects; DROP TABLE projects",
            "SELECT * FROM projects -- comment",
        ):
            res = tool_registry.invoke(db, None, "sql_query", {"action": "query", "source": "demo_projects", "sql": bad_sql})
            _assert("安全拦截" in res, f"T3b SQL 注入/写操作拦截 ({bad_sql}): {res}")

        # 4. browser_action（SSRF 拦截 + 公网 DOM 提取）
        b_ssrf = tool_registry.invoke(db, None, "browser_action", {"action": "inspect", "url": "http://127.0.0.1:8000/health"})
        _assert("拒绝" in b_ssrf, "T4 browser_action 拦截 SSRF")
        b_ok = tool_registry.invoke(db, None, "browser_action", {"action": "inspect", "url": "https://example.com"})
        if "[browser_action:inspect]" in b_ok:
            _assert("Example Domain" in b_ok and "DOM 统计:" in b_ok, "T4 browser_action 公网页面结构化提取成功")
        else:
            print(f"[SKIP-OFFLINE] T4 公网受限优雅降级: {b_ok[:120]}")

        # 5. vision_ocr（上传测试图片 → 识图元数据与模型调用 + 非法路径拦截）
        buf = io.BytesIO()
        Image.new("RGB", (120, 80), color=(34, 197, 94)).save(buf, format="PNG")
        up = httpx.post("http://127.0.0.1:8000/files/upload", files={"file": ("p2_vision_test.png", buf.getvalue(), "image/png")}, timeout=10).json()
        v_out = tool_registry.invoke(db, None, "vision_ocr", {"path": up["path"], "prompt": "这张图片是什么颜色和尺寸？"})
        _assert("[vision_ocr]" in v_out and "120x80" in v_out, f"T5 vision_ocr 读取图片并返回结果:\n{v_out[:240]}")

        v_bad = tool_registry.invoke(db, None, "vision_ocr", {"path": "../../etc/passwd"})
        _assert("不存在或无权访问" in v_bad, "T5b vision_ocr 拦截路径穿越")

        print("\n=== ALL P2 TOOLS E2E & SECURITY TESTS PASSED ===")
    finally:
        db.close()


if __name__ == "__main__":
    main()
