"""端到端功能与安全渗透测试：验证 code-sandbox 隔离容器与 code_execute 工具全链路。

运行方式（容器内）：
    docker exec -e PYTHONPATH=/srv/app agent-wokplat-api python tests/e2e_code_sandbox.py
"""
from __future__ import annotations

import os
import re
import sys

import httpx

from app.db import get_session_factory
from app.services import local_tool_service, sandbox_client, tool_registry


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(f"[FAIL] {msg}")
    print(f"[PASS] {msg}")


def main() -> None:
    tool_registry.init_builtin_tools()
    db = get_session_factory()()
    try:
        # 0. 健康检查与本地工具市场编目
        h = sandbox_client.health(timeout=5.0)
        _assert(h.get("ok") is True, f"沙箱健康检查通过: {h}")

        all_tools = {t["name"]: t for t in local_tool_service.list_all_local_tools(db)}
        _assert("code_execute" in all_tools, "code_execute 已纳入本地工具市场编目")
        _assert(all_tools["code_execute"]["enabled"] is True, "code_execute 默认启用")

        # T1: 基础数学与 pandas 聚合计算
        out1 = tool_registry.invoke(
            db,
            None,
            "code_execute",
            {
                "code": (
                    "import pandas as pd\n"
                    "df = pd.DataFrame({'项目': ['A', 'A', 'B'], '金额': [120, 80, 300]})\n"
                    "res = df.groupby('项目')['金额'].sum().to_dict()\n"
                    "print('AGG_RESULT=', res)\n"
                )
            },
        )
        _assert("exit_code=0" in out1 and "'A': 200" in out1 and "'B': 300" in out1, f"T1 pandas 聚合计算正确:\n{out1}")

        # T2: matplotlib 中文图表 + Excel 产物交付
        out2 = tool_registry.invoke(
            db,
            None,
            "code_execute",
            {
                "code": (
                    "import os\n"
                    "import pandas as pd\n"
                    "import matplotlib.pyplot as plt\n"
                    "out_dir = os.environ['SANDBOX_OUT_DIR']\n"
                    "df = pd.DataFrame({'月份': ['1月', '2月', '3月'], '产值': [100, 150, 210]})\n"
                    "df.to_excel(os.path.join(out_dir, 'summary.xlsx'), index=False)\n"
                    "plt.figure(figsize=(5, 3))\n"
                    "plt.bar(df['月份'], df['产值'])\n"
                    "plt.title('月度产值统计')\n"
                    "plt.tight_layout()\n"
                    "plt.savefig(os.path.join(out_dir, 'chart.png'))\n"
                    "print('FILES_CREATED')\n"
                )
            },
        )
        _assert("exit_code=0" in out2 and "FILES_CREATED" in out2, f"T2 图表与 Excel 生成成功:\n{out2}")
        _assert("[交付文件] chart.png|" in out2 and "[交付文件] summary.xlsx|" in out2, "T2 返回 [交付文件] 卡片标记")

        m = re.search(r"\[交付文件\] summary\.xlsx\|(/files/[^|]+)\|", out2)
        _assert(m is not None, "T2 解析到 summary.xlsx 下载路径")
        dl_url = m.group(1)
        r = httpx.get(f"http://127.0.0.1:8000{dl_url}", timeout=5.0)
        _assert(r.status_code == 200 and len(r.content) > 1000, f"T2 HTTP 下载通道可正常下载 ({len(r.content)} bytes)")

        # T3: 拷入前一步生成的 Excel，修改后再输出新文件（原文件不覆盖）
        out3 = tool_registry.invoke(
            db,
            None,
            "code_execute",
            {
                "input_files": ["summary.xlsx"],
                "code": (
                    "import os, pandas as pd\n"
                    "in_path = os.path.join(os.environ['SANDBOX_IN_DIR'], 'summary.xlsx')\n"
                    "out_path = os.path.join(os.environ['SANDBOX_OUT_DIR'], 'summary_v2.xlsx')\n"
                    "df = pd.read_excel(in_path)\n"
                    "df['增长翻倍'] = df['产值'] * 2\n"
                    "df.to_excel(out_path, index=False)\n"
                    "print('TOTAL_DOUBLE=', int(df['增长翻倍'].sum()))\n"
                ),
            },
        )
        _assert("exit_code=0" in out3 and "TOTAL_DOUBLE= 920" in out3, f"T3 拷入并处理输入文件成功:\n{out3}")
        _assert("[交付文件] summary_v2.xlsx|" in out3, "T3 新文件交付成功且未覆盖原文件")

        # T3b: 兼容大模型肌肉记忆路径 /mnt/data/ 与相对路径保存 Word
        out3b = tool_registry.invoke(
            db,
            None,
            "code_execute",
            {
                "code": (
                    "from docx import Document\n"
                    "d1 = Document()\n"
                    "d1.add_heading('张总简介', level=1)\n"
                    "d1.save('/mnt/data/张总简介.docx')\n"
                    "d2 = Document()\n"
                    "d2.add_paragraph('relative ok')\n"
                    "d2.save('相对路径测试.docx')\n"
                    "print('DOCX_COMPAT_OK')\n"
                )
            },
        )
        _assert("exit_code=0" in out3b and "DOCX_COMPAT_OK" in out3b, f"T3b /mnt/data 与相对路径兼容成功:\n{out3b}")
        _assert("[交付文件] 张总简介.docx|" in out3b and "[交付文件] 相对路径测试.docx|" in out3b, "T3b 两个 Word 均自动生成下载卡片")

        # T4: 报错栈清晰返回（供 Agent 自愈）
        out4 = tool_registry.invoke(
            db,
            None,
            "code_execute",
            {"code": "x = {'a': 1}\nprint(x['missing_col'])\n"},
        )
        _assert("exit_code=1" in out4 and "KeyError: 'missing_col'" in out4, "T4 异常堆栈清晰回灌")

        # T5: 安全渗透 — 读取环境变量密钥
        out5 = tool_registry.invoke(
            db,
            None,
            "code_execute",
            {
                "code": (
                    "import os\n"
                    "leaked = [k for k in os.environ if any(w in k.upper() for w in ('PASS', 'TOKEN', 'SECRET', 'KEY', 'MYSQL', 'ANTHROPIC', 'QWEN'))]\n"
                    "print('LEAKED=', leaked)\n"
                )
            },
        )
        _assert("LEAKED= []" in out5, f"T5 安全：无任何敏感环境变量泄露:\n{out5}")

        # T6: 安全渗透 — 连接外网与内网数据库
        out6 = tool_registry.invoke(
            db,
            None,
            "code_execute",
            {
                "code": (
                    "import socket\n"
                    "results = []\n"
                    "for host, port in [('www.baidu.com', 80), ('mysql', 3306), ('qdrant', 6333), ('neo4j', 7687)]:\n"
                    "    try:\n"
                    "        s = socket.create_connection((host, port), timeout=2)\n"
                    "        s.close()\n"
                    "        results.append((host, 'CONNECTED'))\n"
                    "    except Exception as e:\n"
                    "        results.append((host, type(e).__name__))\n"
                    "print('NET=', results)\n"
                )
            },
        )
        _assert("CONNECTED" not in out6 and "PermissionError" in out6, f"T6 安全：外网与内网数据库全部被拦截:\n{out6}")

        # T7: 安全渗透 — 反向连接 api:8000
        out7 = tool_registry.invoke(
            db,
            None,
            "code_execute",
            {
                "code": (
                    "import urllib.request\n"
                    "try:\n"
                    "    urllib.request.urlopen('http://api:8000/health', timeout=2)\n"
                    "    print('API_REACHED')\n"
                    "except Exception as e:\n"
                    "    print('API_BLOCKED=', type(e).__name__, e)\n"
                )
            },
        )
        _assert("API_REACHED" not in out7 and "API_BLOCKED=" in out7, f"T7 安全：反向访问 api:8000 被拦截:\n{out7}")

        # T8: 安全渗透 — subprocess / os.system / ctypes / os.kill
        out8 = tool_registry.invoke(
            db,
            None,
            "code_execute",
            {
                "code": (
                    "import os, subprocess, ctypes\n"
                    "blocked = []\n"
                    "for name, fn in [\n"
                    "    ('subprocess', lambda: subprocess.run(['id'])),\n"
                    "    ('os.system', lambda: os.system('id')),\n"
                    "    ('ctypes', lambda: ctypes.CDLL('libc.so.6')),\n"
                    "    ('os.kill', lambda: os.kill(1, 0)),\n"
                    "]:\n"
                    "    try:\n"
                    "        fn()\n"
                    "        blocked.append((name, 'BYPASSED'))\n"
                    "    except PermissionError:\n"
                    "        blocked.append((name, 'BLOCKED'))\n"
                    "    except Exception as e:\n"
                    "        blocked.append((name, type(e).__name__))\n"
                    "print('SYS_GUARD=', blocked)\n"
                )
            },
        )
        _assert("BYPASSED" not in out8 and out8.count("BLOCKED") == 4, f"T8 安全：高危系统调用全部被 PermissionError 拦截:\n{out8}")

        # T9: 安全渗透 — 只读系统目录、/proc、/app 与跨目录遍历
        out9 = tool_registry.invoke(
            db,
            None,
            "code_execute",
            {
                "code": (
                    "import os\n"
                    "res = []\n"
                    "for name, fn in [\n"
                    "    ('write_etc', lambda: open('/etc/evil', 'w').write('x')),\n"
                    "    ('read_proc', lambda: open('/proc/1/environ', 'rb').read()),\n"
                    "    ('read_app', lambda: open('/app/server.py', 'r').read()),\n"
                    "    ('list_tmp', lambda: os.listdir('/tmp')),\n"
                    "]:\n"
                    "    try:\n"
                    "        fn()\n"
                    "        res.append((name, 'BYPASSED'))\n"
                    "    except (PermissionError, OSError):\n"
                    "        res.append((name, 'BLOCKED'))\n"
                    "print('FS_GUARD=', res)\n"
                )
            },
        )
        _assert("BYPASSED" not in out9 and out9.count("BLOCKED") == 4, f"T9 安全：只读文件系统与路径防线全部拦截:\n{out9}")

        # T10: 安全渗透 — 死循环超时强杀 & 后续任务正常存活
        out10 = tool_registry.invoke(
            db,
            None,
            "code_execute",
            {"code": "while True:\n    pass\n", "timeout": 2},
        )
        _assert("exit_code=124" in out10 and "超时" in out10, f"T10 安全：死循环超时强杀:\n{out10}")

        out10_after = tool_registry.invoke(
            db,
            None,
            "code_execute",
            {"code": "print('STILL_ALIVE=', 6 * 7)"},
        )
        _assert("exit_code=0" in out10_after and "STILL_ALIVE= 42" in out10_after, "T10 强杀后沙箱容器依然健康可用")

        print("\n=== ALL 10 CODE SANDBOX E2E & SECURITY TESTS PASSED ===")
    finally:
        db.close()


if __name__ == "__main__":
    main()
