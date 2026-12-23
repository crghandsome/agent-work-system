"""离线/跨运行时端到端验证 Zone D 动态防爆压缩策略与四区上下文计量（Python + Node Cordis 双端互通）：

覆盖 7 大核心断言：
1. 插件包结构完整性（`plugins/compress_zone_d/`、`plugin.json`、`dsh_bundle`、`ZoneDCompressorPlugin`）。
2. 门控直通测试：未超限输入在 Python 与 Node Cordis 均 100% 原样透传、不产生句柄。
3. 四大模态结构提炼双端验证（json / log / doc / code），含首尾用户提问句 100% 保留、耗时与压缩率断言。
4. 跨运行时共享暂存池 & `read_zone_d_buffer` 游标精读（`json_filter` / `line_range` / `keyword` / `offset` / `<= 3500 tk` 硬上限截断）。
5. 与 `memory_short_term` 无损存档边界协同 & `after_llm` 阅后即焚清理。
6. 工具 `[交付文件]` 保护、ReAct 步间「近清远淡」滑动衰减（<=250 tk 存根）、三级终极熔断器与 `build_context_usage_snapshot` 四区精确计量。
7. 静态源码与结构防回归校验（`agent_loop.py` `LOOP_SYSTEM` 去重、四区排序；`orchestrator_service.py` `rag_block`/`tool_block` 已移出 `system` 进入 Zone D）。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
ZONE_D_GUARD_PATH = ROOT / "backend" / "app" / "services" / "zone_d_guard.py"
BUILTIN_PATH = ROOT / "backend" / "app" / "plugins" / "builtin.py"
DSH_BUNDLE_PATH = ROOT / "backend" / "app" / "services" / "dsh_bundle.py"
AGENT_LOOP_PATH = ROOT / "backend" / "app" / "services" / "agent_loop.py"
ORCH_PATH = ROOT / "backend" / "app" / "services" / "orchestrator_service.py"
CORDIS_KERNEL_PATH = ROOT / "plugin-runtime" / "src" / "cordis_kernel.js"
ZONE_D_NODE_ENTRY = ROOT / "plugins" / "compress_zone_d" / "index.js"


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


zg = _load_mod("_test_zd_guard", ZONE_D_GUARD_PATH)
bp = _load_mod("_test_zd_builtin", BUILTIN_PATH)
db_mod = _load_mod("_test_zd_dsh_bundle", DSH_BUNDLE_PATH)
PluginContext = bp.PluginContext
ZoneDCompressorPlugin = bp.ZoneDCompressorPlugin
ShortTermMemoryPlugin = bp.ShortTermMemoryPlugin


def _run_node(script_body: str, timeout: int = 30) -> dict:
    proc = subprocess.run(
        ["node", "--input-type=module", "-"],
        input=script_body,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node execution failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    assert lines, f"Node produced empty stdout. STDERR:\n{proc.stderr}"
    return json.loads(lines[-1])


def assert_1_bundle_and_registry():
    pdir = ROOT / "plugins" / "compress_zone_d"
    required = [
        "plugin.json",
        "package.json",
        "cordis.patch.yml",
        "index.js",
        "README.md",
        "icon.svg",
        "locale/en.json",
        "locale/zh.json",
    ]
    for rel in required:
        assert (pdir / rel).exists(), f"缺少插件文件: {pdir / rel}"

    manifest = json.loads((pdir / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["key"] == "compress_zone_d"
    assert manifest["extension_point"] == "ContextCompressor"
    assert manifest["slot_semantics"] == "pipeline"
    hooks = manifest["config"]["_dsh_hooks"]
    for h in ("agent/pre-step", "tools/post-execute", "agent/after-llm"):
        assert h in hooks, f"manifest 缺少钩子 {h}"
    assert "aws:compress_zone_d" in manifest["config"]["_dsh_sections"]
    assert "read_zone_d_buffer" in manifest["config"]["_dsh_tools"]

    assert db_mod.BEHAVIOR_TO_DSL.get("compress_zone_d") == "zone-d-compression"
    assert "compress_zone_d" in bp.PLUGIN_REGISTRY
    tools = ZoneDCompressorPlugin.get_tools()
    assert [t["name"] for t in tools] == ["read_zone_d_buffer"]

    plugin_ns = SimpleNamespace(version_str=manifest.get("version", "1.0.0"), **manifest)
    gen_js = db_mod.render_index_js(plugin_ns)
    for marker in ("read_zone_d_buffer", "agent/pre-step", "tools/post-execute", "agent/after-llm", "systemPrompt"):
        assert marker in gen_js, f"dsh_bundle 生成代码缺少 {marker}"
    print("✓ [Assertion 1] compress_zone_d 插件包结构、清单与 DSH 代码生成一致性校验通过")


def assert_2_non_exceeding_passthrough(storage_dir: Path):
    prev_env = os.environ.get("AWS_PLUGIN_STORAGE_DIR")
    os.environ["AWS_PLUGIN_STORAGE_DIR"] = str(storage_dir)
    try:
        short_input = "帮我总结一下 DeepSeek 上下文 KV Cache prefix 命中原理。"
        ctx = PluginContext(
            session_key="passthru-bot:s1",
            user_input=short_input,
            agent_id="passthru-bot",
            hot_history=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
        )
        res_py = ZoneDCompressorPlugin().apply(ctx, {"zone_d_user_single_max_tokens": 4000})
        assert res_py["user_compressed"] is False
        assert res_py["buffers_count"] == 0
        assert ctx.zone_d_user_view == short_input
        assert not ctx.zone_d_stats.get("spilled_buffers")

        kernel_uri = CORDIS_KERNEL_PATH.resolve().as_uri()
        zd_uri = ZONE_D_NODE_ENTRY.resolve().as_uri()
        storage_js = json.dumps(str(storage_dir))
        res_node = _run_node(f"""
import {{ createHostContext, runWaterfall }} from {json.dumps(kernel_uri)};
import {{ apply }} from {json.dumps(zd_uri)};

const host = createHostContext({{
  agentScope: 'passthru-node',
  pluginKey: 'compress_zone_d',
  storageDir: {storage_js},
}});
apply(host.ctx, {{ zone_d_user_single_max_tokens: 4000 }});
await host.waitReady();

const preHooks = host.listeners.get('agent/pre-step') || [];
const out = await runWaterfall(preHooks, {{
  session_key: 'passthru-node:s1',
  agent_id: 'passthru-node',
  user_input: {json.dumps(short_input, ensure_ascii=False)},
  injected_system: '',
  hot_history: [],
  retrieved_chunks: [],
}});
console.log(JSON.stringify(out));
""")
        assert res_node["zone_d_user_view"] == short_input
        assert res_node["plugin_trace"]["user_compressed"] is False
        assert res_node["plugin_trace"]["buffers_count"] == 0
        print("✓ [Assertion 2] 未超限输入 Python 与 Node Cordis 均 100% 原样直通、零句柄分配")
    finally:
        if prev_env is None:
            os.environ.pop("AWS_PLUGIN_STORAGE_DIR", None)
        else:
            os.environ["AWS_PLUGIN_STORAGE_DIR"] = prev_env


def _make_sample_payloads():
    json_rows = [
        {
            "id": i,
            "service": ["billing", "auth", "search", "gateway"][i % 4],
            "status": "FAILED" if i in (42, 137) else ("WARN" if i % 15 == 0 else "OK"),
            "latency_ms": 1280 if i == 137 else (20 + (i % 50)),
            "message": f"worker-{i % 8} trace=abc{i:04d} detail=" + ("ok" * 15),
        }
        for i in range(180)
    ]
    user_json_payload = (
        "请分析下面这批服务请求日志里 latency_ms 最高的 FAILED 记录：\n\n"
        + json.dumps({"env": "prod", "items": json_rows}, ensure_ascii=False, indent=2)
        + "\n\n【补充要求】请找出具体出错的 idx 和 latency_ms 数值。"
    )

    log_lines = [f"2026-12-07 10:00:{i%60:02d} INFO Worker heartbeat Worker-{i%4} alive seq={i}" for i in range(600)]
    log_lines[280] = "2026-12-07 10:05:12 ERROR PaymentGateway TimeoutError: upstream payment-core port 9443 timed out"
    log_lines[281] = "Traceback (most recent call last):"
    log_lines[282] = '  File "/srv/app/billing.py", line 184, in charge_order'
    log_lines[283] = "    raise ConnectionTimeoutError('PAYMENT_GATEWAY_TIMEOUT_9443')"
    log_lines.extend(
        f"2026-12-07 10:09:{i%60:02d} DEBUG Flush completed batch={i} items=32" for i in range(45)
    )
    tool_log_payload = "\n".join(log_lines) + "\n[交付文件] error_dump.log | /files/error_dump.log | 48200"

    doc_sections = []
    for k in range(1, 16):
        doc_sections.append(
            f"## 第 {k} 章 系统架构第 {k} 模块\n"
            + f"本节详细说明第 {k} 模块的服务拓扑、限流阈值、熔断参数与容灾切换手册。\n"
            + (("当需要排查灰度流量超时或 KV Cache 命中率下跌时，优先核对本章节配置与指标。\n" * 6)
               if k == 9 else ("常规运维操作手册说明与标准巡检清单描述。\n" * 7))
        )
    user_doc_payload = (
        "请阅读下面这份运维架构白皮书，重点提炼 KV Cache 命中率下跌 相关的章节内容：\n\n"
        + "\n".join(doc_sections)
        + "\n\n请只给出核心结论。"
    )

    code_blocks = ["import json\nimport os\nfrom pathlib import Path\n"]
    for idx in range(1, 35):
        code_blocks.append(
            f"def helper_task_{idx}(x: int) -> int:\n"
            f'    """辅助任务 {idx} 的说明文档。"""\n'
            + "".join(f"    v_{j} = x + {j}\n" for j in range(12))
            + "    return v_11\n"
        )
    code_blocks.append(
        "def verify_kv_prefix_integrity(zones: list[str], ratio: float) -> bool:\n"
        '    """校验四区 KV Cache 前缀完整性。"""\n'
        "    if not zones or zones[0] != 'ZoneA':\n"
        "        return False\n"
        "    return ratio >= 0.75\n"
    )
    code_payload = "\n".join(code_blocks)
    return user_json_payload, tool_log_payload, user_doc_payload, code_payload


def assert_3_four_modalities_both_runtimes(storage_dir: Path):
    prev_env = os.environ.get("AWS_PLUGIN_STORAGE_DIR")
    os.environ["AWS_PLUGIN_STORAGE_DIR"] = str(storage_dir)
    try:
        user_json, tool_log, user_doc, code_src = _make_sample_payloads()
        cfg = {"zone_d_user_single_max_tokens": 1200, "zone_d_tool_single_max_tokens": 1000, "zone_d_hard_cap_tokens": 4000}

        # Python 4 modalities
        pad = zg.get_or_create_scratchpad("mod-py:s1", "mod-py")
        t0 = time.perf_counter()
        j_view, j_meta = zg.guard_zone_d_input(pad=pad, kind="user", source="user_input", raw_text=user_json, query="FAILED latency_ms idx", available_budget=1500, cfg=cfg)
        l_view, l_meta = zg.guard_zone_d_input(pad=pad, kind="tool", source="fetch_logs", raw_text=tool_log, query="PaymentGateway TimeoutError", available_budget=1200, cfg=cfg)
        d_view, d_meta = zg.guard_zone_d_input(pad=pad, kind="user", source="user_input", raw_text=user_doc, query="KV Cache 命中率下跌", available_budget=1500, cfg=cfg)
        c_view, c_meta = zg.guard_zone_d_input(pad=pad, kind="tool", source="read_repo_file", raw_text=code_src, query="verify_kv_prefix_integrity", available_budget=1200, cfg=cfg)
        elapsed_ms = (time.perf_counter() - t0) * 1000

        assert j_meta["compressed"] and j_meta["modality"] == "json" and j_meta["saved_pct"] >= 50
        assert "【用户提问/指令】" in j_view and "【用户补充提问/要求】" in j_view and j_meta["buf_id"] in j_view
        assert "status=" in j_view or "FAILED" in j_view
        assert l_meta["compressed"] and l_meta["modality"] == "log" and "PAYMENT_GATEWAY_TIMEOUT_9443" in l_view
        assert "[交付文件] error_dump.log | /files/error_dump.log | 48200" in l_view
        assert d_meta["compressed"] and d_meta["modality"] == "doc" and "第 9 章" in d_view and "请只给出核心结论" in d_view
        assert c_meta["compressed"] and c_meta["modality"] == "code" and "verify_kv_prefix_integrity" in c_view and "zones[0] != 'ZoneA'" in c_view
        assert elapsed_ms < 250, f"4 模态压缩总耗时过高: {elapsed_ms:.1f}ms"

        # Node Cordis JSON + Log + Doc + Code
        kernel_uri = CORDIS_KERNEL_PATH.resolve().as_uri()
        zd_uri = ZONE_D_NODE_ENTRY.resolve().as_uri()
        storage_js = json.dumps(str(storage_dir))
        node_out = _run_node(f"""
import {{ createHostContext, runWaterfall }} from {json.dumps(kernel_uri)};
import {{ apply }} from {json.dumps(zd_uri)};

const host = createHostContext({{
  agentScope: 'mod-node',
  pluginKey: 'compress_zone_d',
  storageDir: {storage_js},
}});
apply(host.ctx, {json.dumps(cfg)});
await host.waitReady();

const preHooks = host.listeners.get('agent/pre-step') || [];
const postHooks = host.listeners.get('tools/post-execute') || [];

const preJ = await runWaterfall(preHooks, {{
  session_key: 'mod-node:s_json', agent_id: 'mod-node',
  user_input: {json.dumps(user_json, ensure_ascii=False)},
  injected_system: '', hot_history: [], retrieved_chunks: [],
}});
const postL = await runWaterfall(postHooks, {{
  tool: 'fetch_logs', args: {{}},
  observation: {json.dumps(tool_log, ensure_ascii=False)},
  context: {{ session_key: 'mod-node:s_json', agent_id: 'mod-node', raw_user_input: '查报错', zone_d_stats: preJ.zone_d_stats }},
}});
const preD = await runWaterfall(preHooks, {{
  session_key: 'mod-node:s_doc', agent_id: 'mod-node',
  user_input: {json.dumps(user_doc, ensure_ascii=False)},
  injected_system: '', hot_history: [], retrieved_chunks: [],
}});
const postC = await runWaterfall(postHooks, {{
  tool: 'read_repo_file', args: {{ query: 'verify_kv_prefix_integrity' }},
  observation: {json.dumps(code_src, ensure_ascii=False)},
  context: {{ session_key: 'mod-node:s_doc', agent_id: 'mod-node', raw_user_input: '看 verify_kv_prefix_integrity' }},
}});

console.log(JSON.stringify({{ preJ, postL, preD, postC }}));
""")
        assert node_out["preJ"]["plugin_trace"]["user_compressed"] is True
        assert node_out["preJ"]["zone_d_stats"]["user_guard"]["modality"] == "json"
        assert "【用户补充提问/要求】" in node_out["preJ"]["zone_d_user_view"]
        assert node_out["postL"]["plugin_trace"]["modality"] == "log"
        assert "PAYMENT_GATEWAY_TIMEOUT_9443" in node_out["postL"]["observation"]
        assert "[交付文件] error_dump.log" in node_out["postL"]["observation"]
        assert node_out["preD"]["zone_d_stats"]["user_guard"]["modality"] == "doc"
        assert "第 9 章" in node_out["preD"]["zone_d_user_view"]
        assert node_out["postC"]["plugin_trace"]["modality"] == "code"
        assert "verify_kv_prefix_integrity" in node_out["postC"]["observation"]
        print(f"✓ [Assertion 3] 四大模态(json/log/doc/code) Python({elapsed_ms:.1f}ms) 与 Node Cordis 双端提炼、指令保留与交付文件保护通过")
        zg.clear_turn_scratch("mod-py:s1", "mod-py")
    finally:
        if prev_env is None:
            os.environ.pop("AWS_PLUGIN_STORAGE_DIR", None)
        else:
            os.environ["AWS_PLUGIN_STORAGE_DIR"] = prev_env


def assert_4_cross_runtime_buffer_reader(storage_dir: Path):
    prev_env = os.environ.get("AWS_PLUGIN_STORAGE_DIR")
    os.environ["AWS_PLUGIN_STORAGE_DIR"] = str(storage_dir)
    try:
        # Step A: Node compresses -> Python executes read_zone_d_buffer on disk scratchpad
        pad_id = "mod-node:s_json"
        # D_USER_0 (json) and D_TOOL_1 (log) were persisted in assert_3 under mod-node:s_json!
        out_json_filter = zg.execute_read_zone_d_buffer(
            {"buf_id": "D_USER_0", "json_filter": "status=FAILED"},
            session_key=pad_id,
            agent_id="mod-node",
        )
        assert "[idx=42]" in out_json_filter and "[idx=137]" in out_json_filter and "1280" in out_json_filter

        out_kw = zg.execute_read_zone_d_buffer(
            {"buf_id": "D_TOOL_1", "keyword": "PAYMENT_GATEWAY_TIMEOUT_9443"},
            session_key=pad_id,
            agent_id="mod-node",
        )
        assert "L281" in out_kw and "charge_order" in out_kw

        out_range = zg.execute_read_zone_d_buffer(
            {"buf_id": "D_TOOL_1", "line_range": "279-286"},
            session_key=pad_id,
            agent_id="mod-node",
        )
        assert "L281: 2026-12-07 10:05:12 ERROR PaymentGateway" in out_range

        # Verify hard clamp max_tokens <= 3500 even if LLM asks for 99999
        out_clamped = zg.execute_read_zone_d_buffer(
            {"buf_id": "D_TOOL_1", "offset": 0, "max_tokens": 999999},
            session_key=pad_id,
            agent_id="mod-node",
        )
        assert zg.estimate_tokens(out_clamped) <= 3700  # header/footer + <=3500 tk body

        # Step B: Python compresses -> Node executes read_zone_d_buffer tool!
        user_json, _, _, _ = _make_sample_payloads()
        py_ctx = PluginContext(session_key="py2node:s9", user_input=user_json, agent_id="py2node")
        ZoneDCompressorPlugin().apply(py_ctx, {"zone_d_user_single_max_tokens": 1200})

        kernel_uri = CORDIS_KERNEL_PATH.resolve().as_uri()
        zd_uri = ZONE_D_NODE_ENTRY.resolve().as_uri()
        storage_js = json.dumps(str(storage_dir))
        node_read = _run_node(f"""
import {{ createHostContext }} from {json.dumps(kernel_uri)};
import {{ apply }} from {json.dumps(zd_uri)};

const host = createHostContext({{
  agentScope: 'py2node',
  pluginKey: 'compress_zone_d',
  storageDir: {storage_js},
}});
apply(host.ctx, {{}});
await host.waitReady();
const tool = host.tools.find((t) => t.name === 'read_zone_d_buffer');
const out = await tool.execute({{
  buf_id: 'D_USER_0',
  json_filter: 'status=FAILED',
  max_tokens: 99999,
}}, {{ agentScope: 'py2node', context: {{ session_key: 'py2node:s9', agent_id: 'py2node' }} }});
console.log(JSON.stringify({{ out }}));
""")
        assert "[idx=137]" in node_read["out"] and "FAILED" in node_read["out"]
        zg.clear_turn_scratch("py2node:s9", "py2node")
        print("✓ [Assertion 4] Node <-> Python 共享暂存区互通 & read_zone_d_buffer(过滤/行号/关键词/<=3500上限) 通过")
    finally:
        if prev_env is None:
            os.environ.pop("AWS_PLUGIN_STORAGE_DIR", None)
        else:
            os.environ["AWS_PLUGIN_STORAGE_DIR"] = prev_env


def assert_5_stm_lossless_boundary_and_burn(storage_dir: Path):
    prev_env = os.environ.get("AWS_PLUGIN_STORAGE_DIR")
    os.environ["AWS_PLUGIN_STORAGE_DIR"] = str(storage_dir)
    try:
        user_json, _, _, _ = _make_sample_payloads()
        sk = "stm-zd-bot:s100"
        ctx = PluginContext(session_key=sk, user_input=user_json, raw_user_input=user_json, agent_id="stm-zd-bot")
        stm = ShortTermMemoryPlugin()
        zd = ZoneDCompressorPlugin()

        # Pre-step: STM first, Zone D second
        stm.apply(ctx, {})
        zd.apply(ctx, {"zone_d_user_single_max_tokens": 1200})
        assert ctx.zone_d_user_view != user_json
        assert "[Zone D 压缩视图 | 句柄: D_USER_0" in ctx.zone_d_user_view

        scratch_path = storage_dir / "stm-zd-bot" / "compress_zone_d" / "scratch_s100.json"
        assert scratch_path.is_file(), "前置压缩后应落盘共享暂存 scratch_s100.json"

        # After-llm: restore raw user_input for STM lossless archive, then burn scratchpad
        ctx.user_input = user_json
        ans = "已完成分析，idx=137 延迟最高为 1280ms。"
        stm.after_run(ctx, ans, {"high_watermark_turns": 20})
        zd.after_run(ctx, ans, {})

        assert not scratch_path.exists(), "after_llm 结束后应阅后即焚删除 scratch_s100.json"
        turns_path = storage_dir / "stm-zd-bot" / "memory_short_term" / "turns_s100.json"
        assert turns_path.is_file()
        turns_data = json.loads(turns_path.read_text(encoding="utf-8"))
        turn_list = turns_data if isinstance(turns_data, list) else turns_data.get("turns", [])
        saved_u = turn_list[-1]["user_content"]
        assert saved_u == user_json, "STM 归档的用户原文必须 100% 无损（绝不能存 Zone D 压缩视图）"
        print("✓ [Assertion 5] 与 memory_short_term 无损存档边界协同 & after_llm 阅后即焚清理通过")
    finally:
        if prev_env is None:
            os.environ.pop("AWS_PLUGIN_STORAGE_DIR", None)
        else:
            os.environ["AWS_PLUGIN_STORAGE_DIR"] = prev_env


def assert_6_react_aging_circuit_breaker_and_snapshot(storage_dir: Path):
    prev_env = os.environ.get("AWS_PLUGIN_STORAGE_DIR")
    os.environ["AWS_PLUGIN_STORAGE_DIR"] = str(storage_dir)
    try:
        big_obs_1 = "工具「search_logs」的结果：\n[Zone D 压缩视图 | 句柄: D_TOOL_1 | 模态: 日志]\n" + ("明细行内容...\n" * 180) + "\n\n继续你的决策。"
        big_obs_2 = "工具「read_zone_d_buffer」的结果：\n[D_TOOL_1]\n" + ("最新堆栈...\n" * 60) + "\n\n继续你的决策。"
        msgs = [
            {"role": "user", "content": "历史问题"},
            {"role": "assistant", "content": "历史回答"},
            {"role": "user", "content": "当前超长问题"},
            {"role": "assistant", "content": '{"thought":"check logs","action":"search_logs","action_args":{}}'},
            {"role": "user", "content": big_obs_1},
            {"role": "assistant", "content": '{"thought":"read D_TOOL_1","action":"read_zone_d_buffer","action_args":{"buf_id":"D_TOOL_1"}}'},
            {"role": "user", "content": big_obs_2},
        ]
        aged, aged_cnt = zg.age_react_messages(msgs, zone_d_start_idx=2, stub_max_tokens=250)
        assert aged_cnt == 1, f"应折叠第 1 步旧观察而保留最新 1 步，实际 aged_cnt={aged_cnt}"
        assert "[已折叠前序工具结果 | 工具: search_logs" in aged[4]["content"]
        assert "D_TOOL_1" in aged[4]["content"]
        assert zg.estimate_tokens(aged[4]["content"]) <= 265
        assert aged[6]["content"] == big_obs_2, "最新 1 步观察必须保留完整视图"

        # 终极熔断器 L1/L2/L3 验证（设定较小的模型窗口）
        cb_msgs = [
            {"role": "user", "content": "Zone C 旧轮次 1 " * 120},
            {"role": "assistant", "content": "Zone C 旧回复 1 " * 120},
            {"role": "user", "content": "Zone D 初始长文本 " * 320},
            {"role": "assistant", "content": '{"thought":"step1","action":"t1","action_args":{}}'},
            {"role": "user", "content": "工具「t1」的结果：\n" + ("长结果" * 450)},
        ]
        sys_txt = "静态系统指令 " * 40
        _, out_cb, lvl = zg.enforce_pre_gateway_circuit_breaker(
            sys_txt, cb_msgs, zone_d_start_idx=2,
            cfg={"context_window_tokens": 3600, "zone_d_safety_margin_tokens": 500},
        )
        assert lvl >= 2, f"预期触发多级熔断，实际 level={lvl}"
        total_after_cb = zg.estimate_tokens(sys_txt) + sum(zg.estimate_tokens(m["content"]) for m in out_cb)
        assert total_after_cb <= 2700, f"熔断后总 token {total_after_cb} 仍超出目标安全上限"

        # build_context_usage_snapshot 四区计数核对
        pad = zg.ZoneDScratchpad(session_key="snap:s1", agent_id="snap")
        user_json, _, _, _ = _make_sample_payloads()
        uv, _ = zg.guard_zone_d_input(pad=pad, kind="user", source="user_input", raw_text=user_json, available_budget=1500, cfg={"zone_d_user_single_max_tokens": 1200})
        pad.buffer_reads_count = 2
        snap = zg.build_context_usage_snapshot(
            model="deepseek-chat",
            cfg={"zone_d_user_single_max_tokens": 1200},
            zone_a_parts={"role_and_prompt": 400, "skills": 150, "tools_schema": 300},
            zone_b_tokens=220,
            zone_b_meta={"topics_count": 3, "archived_watermark_seq": 12},
            zone_c_messages=[{"role": "user", "content": "上一轮消息"}, {"role": "assistant", "content": "上一轮回复"}],
            zone_d_user_tokens=zg.estimate_tokens(uv),
            zone_d_rag_tokens=180,
            zone_d_tool_tokens=320,
            zone_d_react_decision_tokens=90,
            raw_user_tokens=zg.estimate_tokens(user_json),
            raw_rag_tokens=180,
            raw_tool_tokens=1200,
            pad=pad,
            plugin_active=True,
            stm_active=True,
            aged_steps_count=1,
            circuit_breaker_level=0,
        )
        z = snap["zones"]
        assert snap["total_tokens"] == z["A"]["tokens"] + z["B"]["tokens"] + z["C"]["tokens"] + z["D"]["tokens"]
        assert snap["kv_cache_prefix_tokens"] == z["A"]["tokens"] + z["B"]["tokens"] + z["C"]["tokens"]
        assert snap["compressed_any"] is True and snap["saved_tokens_total"] > 0
        assert z["B"]["topics_count"] == 3 and z["B"]["archived_watermark_seq"] == 12
        assert z["D"]["aged_steps_count"] == 1 and z["D"]["buffer_reads_count"] == 2
        assert len(z["D"]["spilled_buffers"]) == 1 and z["D"]["spilled_buffers"][0]["buf_id"] == "D_USER_0"
        zg.clear_turn_scratch("snap:s1", "snap")
        print("✓ [Assertion 6] ReAct 步间衰减、三级终极熔断器与四区上下文计量快照校验通过")
    finally:
        if prev_env is None:
            os.environ.pop("AWS_PLUGIN_STORAGE_DIR", None)
        else:
            os.environ["AWS_PLUGIN_STORAGE_DIR"] = prev_env


def assert_7_four_zone_physical_layout_integrity():
    al_src = AGENT_LOOP_PATH.read_text(encoding="utf-8")
    assert "用户目标：{goal}" not in al_src, "agent_loop.LOOP_SYSTEM 不得再混入每轮变化的 {goal}"
    assert "请结合对话末尾的最新用户消息完成目标" in al_src
    assert "age_react_messages" in al_src and "enforce_pre_gateway_circuit_breaker" in al_src
    assert '{"type": "context_usage", "usage": snap}' in al_src

    orch_src = ORCH_PATH.read_text(encoding="utf-8")
    assert "GENERAL_SYSTEM + _caps + (f\"\\n\\n{zone_b}\" if zone_b else \"\") + rag_block + tool_block" not in orch_src, \
        "orchestrator_service 不得再把 rag_block + tool_block 拼在 system 尾部破坏 Zone A/C KV Cache"
    assert "direct_system + rag_block + tool_block" not in orch_src
    assert '{"type": "context_usage", "usage": context_usage}' in orch_src
    assert "_orch_zone_d_pre" in orch_src and "_orch_zone_d_after_tool" in orch_src and "_orch_zone_d_post" in orch_src
    print("✓ [Assertion 7] agent_loop & orchestrator_service 四区物理排序防破窗校验通过")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="zone_d_e2e_"))
    try:
        assert_1_bundle_and_registry()
        assert_2_non_exceeding_passthrough(tmp)
        assert_3_four_modalities_both_runtimes(tmp)
        assert_4_cross_runtime_buffer_reader(tmp)
        assert_5_stm_lossless_boundary_and_burn(tmp)
        assert_6_react_aging_circuit_breaker_and_snapshot(tmp)
        assert_7_four_zone_physical_layout_integrity()
        print("\nPASS-ZONE-D-COMPRESSION ✓ 所有 7 项双端端到端测试全部通过")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
