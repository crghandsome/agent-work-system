"""端到端功能与安全测试：验证 P0 核心工具集（时间、会话级文件读写解析、SSRF-safe 网页抓取与联网搜索）。

运行方式（容器内）：
    docker exec -e PYTHONPATH=/srv/app agent-wokplat-api python tests/e2e_p0_tools.py
"""
from __future__ import annotations

import re

import httpx

from app.db import get_session_factory
from app.services import local_tool_service, tool_registry


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(f"[FAIL] {msg}")
    print(f"[PASS] {msg}")


def main() -> None:
    tool_registry.init_builtin_tools()
    db = get_session_factory()()
    try:
        # 0. 本地工具市场与主 Agent 挂载校验
        all_lt = {t["name"]: t for t in local_tool_service.list_all_local_tools(db)}
        orch_names = {t["name"] for t in tool_registry.list_tools_for_orchestrator(db)}
        for name in ("get_current_time", "file_list", "file_read", "file_write", "web_fetch", "web_search"):
            _assert(name in all_lt and all_lt[name]["enabled"], f"本地工具市场已注册并默认启用: {name}")
            _assert(name in orch_names, f"主 Agent 可调用工具包含: {name}")

        # 1. get_current_time（当前时间 + 偏移天数 + 工作日推算）
        t_out = tool_registry.invoke(
            db, None, "get_current_time",
            {"timezone": "Asia/Shanghai", "offset_days": -7, "offset_workdays": 3},
        )
        _assert("当前时间:" in t_out and "紧凑格式:" in t_out, f"T1 时间格式完整:\n{t_out}")
        _assert("自然日偏移(-7天):" in t_out and "工作日偏移(+3工作日):" in t_out, "T1 自然日与工作日推算正常")

        # 2. file_write（写出 Markdown + 交付卡片 + HTTP 下载 + 追加）
        w_out = tool_registry.invoke(
            db, None, "file_write",
            {"filename": "p0_test_note.md", "content": "# P0 验收测试\n第一行内容\n"},
        )
        _assert("[交付文件] p0_test_note.md|" in w_out, f"T2 file_write 返回交付标记:\n{w_out}")
        m = re.search(r"\[交付文件\] p0_test_note\.md\|(/files/([^/]+)/p0_test_note\.md)\|", w_out)
        _assert(m is not None, "T2 解析到下载链接与 run_key")
        dl_url, rk = m.group(1), m.group(2)

        w_app = tool_registry.invoke(
            db, None, "file_write",
            {"filename": "p0_test_note.md", "content": "第二行追加内容\n", "run_key": rk, "append": True},
        )
        _assert("[file_write]" in w_app, "T2 file_write 追加写入成功")

        r = httpx.get(f"http://127.0.0.1:8000{dl_url}", timeout=5.0)
        _assert(r.status_code == 200 and "第二行追加内容" in r.text, "T2 HTTP /files 下载内容完整")

        # 2b. file_write 安全拦截（非法扩展名与路径穿越）
        w_bad_ext = tool_registry.invoke(db, None, "file_write", {"filename": "a.docx", "content": "x"})
        _assert("code_execute" in w_bad_ext, "T2b file_write 拒绝二进制扩展名并提示使用 code_execute")
        w_trav = tool_registry.invoke(db, None, "file_write", {"filename": "../evil.txt", "content": "x"})
        _assert("非法文件名" in w_trav, "T2b file_write 拦截路径穿越")

        # 3. file_list 与 file_read（含分页读取 + 路径穿越拦截）
        l_out = tool_registry.invoke(db, None, "file_list", {"run_key": rk})
        _assert(f"{rk}/p0_test_note.md" in l_out, f"T3 file_list 列出产物文件:\n{l_out}")

        r_out = tool_registry.invoke(db, None, "file_read", {"path": f"{rk}/p0_test_note.md", "offset": 0, "max_chars": 500})
        _assert("P0 验收测试" in r_out and "第二行追加内容" in r_out, "T3 file_read 正确读取全文")

        r_trav = tool_registry.invoke(db, None, "file_read", {"path": "../../etc/passwd"})
        _assert("不存在或无权访问" in r_trav, "T3b file_read 拦截目录穿越")

        # 4. 联动测试：code_execute 生成 Word → file_read 直接解析 Word 正文
        c_out = tool_registry.invoke(
            db, None, "code_execute",
            {
                "code": (
                    "from docx import Document\n"
                    "d = Document()\n"
                    "d.add_heading('联调测试报告', level=1)\n"
                    "d.add_paragraph('核心指标：完成率 98.5%')\n"
                    "d.save('combo_test.docx')\n"
                )
            },
        )
        _assert("exit_code=0" in c_out and "[交付文件] combo_test.docx|" in c_out, "T4 code_execute 生成 Word 成功")
        r_docx = tool_registry.invoke(db, None, "file_read", {"path": "combo_test.docx"})
        _assert("联调测试报告" in r_docx and "98.5%" in r_docx, f"T4 file_read 直接解析沙箱生成的 Word:\n{r_docx}")

        # 5. web_fetch 安全测试（SSRF 全拦截）
        for bad_url in (
            "http://127.0.0.1:8000/health",
            "http://localhost:8000/health",
            "http://mysql:3306/",
            "http://code-sandbox:8096/health",
            "http://169.254.169.254/latest/meta-data/",
            "http://192.168.1.1/",
            "file:///etc/passwd",
        ):
            res = tool_registry.invoke(db, None, "web_fetch", {"url": bad_url})
            _assert("被拒绝" in res, f"T5 SSRF 拦截 ({bad_url}): {res}")

        # 5b. web_fetch 公网抓取测试（环境可联网时验证正文清洗）
        pub = tool_registry.invoke(db, None, "web_fetch", {"url": "https://example.com", "max_chars": 2000})
        if "[web_fetch]" in pub:
            _assert("Example Domain" in pub, f"T5b web_fetch 公网抓取与 HTML 清洗成功:\n{pub[:300]}")
        else:
            print(f"[SKIP-OFFLINE] T5b 公网受限，已优雅降级: {pub[:160]}")

        # 6. web_search 调用冒烟测试
        ws = tool_registry.invoke(db, None, "web_search", {"query": "FastAPI Python", "max_results": 3})
        _assert(isinstance(ws, str) and len(ws) > 0, f"T6 web_search 返回正常（无异常崩溃）: {ws[:120]}")

        print("\n=== ALL P0 TOOLS E2E & SECURITY TESTS PASSED ===")
    finally:
        db.close()


if __name__ == "__main__":
    main()
