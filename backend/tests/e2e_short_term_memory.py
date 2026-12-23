"""离线/跨运行时端到端验证 `memory_short_term` 短期记忆插件（Python + Node Cordis 双端互通）：

覆盖 5 大核心断言：
1. 插件包完整性：旧 `memory_simple` / `memory_semantic` 已移除，新 `memory_short_term` 包与 `dsh_bundle` / `ShortTermMemoryPlugin` 契约齐备。
2. Node Cordis (`cordis_kernel.js` + `plugins/memory_short_term/index.js`) <-> Python (`ShortTermMemoryPlugin`) 共享持久化互通。
3. 连续主题聚拢、跨主题跳回（A→B→A 合并二维 spans）、Zone C 热窗口水位裁剪与超长单轮折叠/分片读取（`:offset=`）。
4. 防旧方案污染四道防线（未压缩盲区否定词实时轻钩子 PENDING_HOT → 压缩回填、SUPERSEDED 检索降权与追溯豁免、出库红牌封条、PARTIAL_PATCHED 强绑新补丁、REVERT 撤销作废）在 Python 与 Node 双端验证。
5. Zone D 阅后即焚（tool_digest 不重复落盘正文）、SPLIT_SUBTOPIC 超长主题分卷 (`T_xx_p2`)、视图 LRU 折叠与 `delete_stm_session_storage` 清理。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BUILTIN_PATH = ROOT / "backend" / "app" / "plugins" / "builtin.py"
DSH_BUNDLE_PATH = ROOT / "backend" / "app" / "services" / "dsh_bundle.py"
CORDIS_KERNEL_PATH = ROOT / "plugin-runtime" / "src" / "cordis_kernel.js"
STM_NODE_ENTRY = ROOT / "plugins" / "memory_short_term" / "index.js"


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bp = _load_mod("_test_stm_builtin", BUILTIN_PATH)
db_mod = _load_mod("_test_stm_dsh_bundle", DSH_BUNDLE_PATH)
PluginContext = bp.PluginContext
ShortTermMemoryPlugin = bp.ShortTermMemoryPlugin
delete_stm_session_storage = bp.delete_stm_session_storage


def _run_node(script_body: str, timeout: int = 30) -> dict:
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script_body],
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


def assert_1_plugin_structure_and_manifest():
    assert not (ROOT / "plugins" / "memory_simple").exists(), "旧目录 plugins/memory_simple 未清除"
    assert not (ROOT / "plugins" / "memory_semantic").exists(), "旧目录 plugins/memory_semantic 未清除"

    pdir = ROOT / "plugins" / "memory_short_term"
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
    assert manifest["key"] == "memory_short_term"
    assert manifest["extension_point"] == "MemoryProvider"
    assert manifest["slot_semantics"] == "single"
    assert "agent/pre-step" in manifest["config"]["_dsh_hooks"]
    assert "agent/after-llm" in manifest["config"]["_dsh_hooks"]
    assert "recall_short_term_memory" in manifest["config"]["_dsh_tools"]

    assert "memory_short_term" in db_mod.BEHAVIOR_TO_DSL
    assert "memory_short_term" in bp.PLUGIN_REGISTRY
    assert "memory_simple" not in bp.PLUGIN_REGISTRY and "memory_semantic" not in bp.PLUGIN_REGISTRY
    tools = ShortTermMemoryPlugin.get_tools()
    assert [t["name"] for t in tools] == ["recall_short_term_memory"]

    from types import SimpleNamespace
    plugin_ns = SimpleNamespace(version_str=manifest.get("version", "1.0.0"), **manifest)
    gen_js = db_mod.render_index_js(plugin_ns)
    for marker in ("recall_short_term_memory", "agent/pre-step", "agent/after-llm", "systemPrompt"):
        assert marker in gen_js, f"dsh_bundle 生成代码中缺少 {marker}"
    print("✓ [Assertion 1] 插件包结构、旧插件清理与契约齐备校验通过")


def assert_2_node_python_shared_storage(storage_dir: Path):
    kernel_uri = CORDIS_KERNEL_PATH.resolve().as_uri()
    stm_uri = STM_NODE_ENTRY.resolve().as_uri()
    storage_js = json.dumps(str(storage_dir))

    # Node 写入 Turn 1 & Turn 2（high_watermark_turns=2 触发 Node 侧归档第 1 轮）
    res_node_1 = _run_node(f"""
import {{ createHostContext, runWaterfall }} from {json.dumps(kernel_uri)};
import {{ apply }} from {json.dumps(stm_uri)};

const host = createHostContext({{
  agentScope: 'interop-bot',
  pluginKey: 'memory_short_term',
  storageDir: {storage_js},
}});
const cfg = {{ high_watermark_turns: 2, min_hot_turns: 1, llm_segment: false, embedding_provider: 'hashing', rerank_provider: 'hashing' }};
apply(host.ctx, cfg);
await host.waitReady();

const afterHooks = host.listeners.get('agent/after-llm') || [];
const a1 = await runWaterfall(afterHooks, {{
  user_input: '请记住主库连接串是 pg-prod-master:5432，数据库名 orders_v3。',
  answer: '已记录主库连接地址 pg-prod-master:5432 与库名 orders_v3。',
  tool_digest: [],
  context: {{ session_key: 'interop-bot:s1', agent_id: 'interop-bot' }},
}});
const a2 = await runWaterfall(afterHooks, {{
  user_input: '另外前端接口网关超时先调成 4500ms。',
  answer: '明白，前端网关超时设置为 4500ms。',
  tool_digest: [],
  context: {{ session_key: 'interop-bot:s1', agent_id: 'interop-bot' }},
}});

const preHooks = host.listeners.get('agent/pre-step') || [];
const pre = await runWaterfall(preHooks, {{
  session_key: 'interop-bot:s1',
  agent_id: 'interop-bot',
  history_input: [],
}});
const secs = await host.systemPrompt.assemble({{ session_key: 'interop-bot:s1', agent_id: 'interop-bot' }});
const tool = host.tools.find((t) => t.name === 'recall_short_term_memory');
const recall = await tool.execute({{ query: '数据库 orders_v3' }}, {{ agentScope: 'interop-bot', context: {{ session_key: 'interop-bot:s1', agent_id: 'interop-bot' }} }});
console.log(JSON.stringify({{ a1, a2, pre, secs, recall }}));
""")
    assert res_node_1["a2"]["plugin_trace"]["compacted"] >= 1, res_node_1
    assert "pg-prod-master:5432" in res_node_1["recall"], res_node_1["recall"]
    assert res_node_1["secs"] and "T_01" in res_node_1["secs"][0]["text"], res_node_1["secs"]

    # Python 读取 Node 写入的同一份 idx/turns 文件
    stm = ShortTermMemoryPlugin()
    cfg = {"high_watermark_turns": 2, "min_hot_turns": 1, "llm_segment": False}
    ctx_py = PluginContext(session_key="interop-bot:s1", user_input="核对刚才的数据库配置")
    pre_py = stm.apply(ctx_py, cfg)
    assert pre_py["zone_b_injected"] and pre_py["archived_watermark_seq"] == 1, pre_py
    assert "### 会话短期记忆目录" in ctx_py.injected_system and "T_01" in ctx_py.injected_system
    hot_txt = "\n".join(m["content"] for m in (ctx_py.hot_history or []))
    assert "4500ms" in hot_txt and "pg-prod-master:5432" not in hot_txt, f"Zone C 裁剪失败: {ctx_py.hot_history}"

    recalled_py = stm.execute_tool("recall_short_term_memory", {"topic_id": "T_01"}, session_key="interop-bot:s1", config=cfg)
    assert "pg-prod-master:5432" in recalled_py and "orders_v3" in recalled_py, recalled_py

    # Python 追加第 3 轮（触发第 2 轮归档），再由 Node 读回验证
    after_py = stm.after_run(ctx_py, "已核对 orders_v3 配置并记录第 3 轮。", cfg)
    assert after_py["turn_seq"] == 3 and after_py["archived_watermark_seq"] == 2, after_py

    res_node_2 = _run_node(f"""
import {{ createHostContext, runWaterfall }} from {json.dumps(kernel_uri)};
import {{ apply }} from {json.dumps(stm_uri)};

const host = createHostContext({{
  agentScope: 'interop-bot',
  pluginKey: 'memory_short_term',
  storageDir: {storage_js},
}});
const cfg = {{ high_watermark_turns: 2, min_hot_turns: 1, llm_segment: false, embedding_provider: 'hashing', rerank_provider: 'hashing' }};
apply(host.ctx, cfg);
await host.waitReady();

const preHooks = host.listeners.get('agent/pre-step') || [];
const pre = await runWaterfall(preHooks, {{
  session_key: 'interop-bot:s1',
  agent_id: 'interop-bot',
  history_input: [],
}});
const tool = host.tools.find((t) => t.name === 'recall_short_term_memory');
const recall2 = await tool.execute({{ turn_range: '2' }}, {{ agentScope: 'interop-bot', context: {{ session_key: 'interop-bot:s1', agent_id: 'interop-bot' }} }});
console.log(JSON.stringify({{ pre, recall2 }}));
""")
    assert res_node_2["pre"]["plugin_trace"]["total_turns"] == 3, res_node_2["pre"]
    assert res_node_2["pre"]["plugin_trace"]["archived_watermark_seq"] == 2, res_node_2["pre"]
    assert "4500ms" in res_node_2["recall2"], res_node_2["recall2"]
    print("✓ [Assertion 2] Node Cordis 与 Python 共享 plugin-storage 双向读写互通通过")


def assert_3_spans_jump_hot_window_and_long_turn():
    stm = ShortTermMemoryPlugin()
    cfg = {
        "high_watermark_turns": 8,
        "min_hot_turns": 1,
        "topic_split_turns": 15,
        "topic_split_tokens": 20000,
        "single_turn_preview_tokens": 500,
        "llm_segment": False,
    }
    sk = "arch-bot:s_jump"
    dialogue = [
        # T_01 (Topic A: PostgreSQL sharding 分库分表) turns 1..3
        (
            "设计 PostgreSQL sharding 分库分表架构，订单表 order_id 按 shard_key 哈希拆分到 16 个分片节点。",
            "好的，order_id 采用 hash shard_key 路由到 16 个 PostgreSQL 分库分表节点，支持跨分片聚合查询。",
        ),
        (
            "那这个 PostgreSQL sharding 分库分表架构下 Seata AT 分布式事务如何确保幂等？",
            "通过 Seata AT 全局事务 XID 加本地幂等表与 shard_key 联合唯一索引即可避免重复扣减。",
        ),
        (
            "接着看 PostgreSQL sharding 分库分表订单冷热数据按 180 天归档到冷库怎么查？",
            "超过 180 天的 order_id 订单迁移至冷库归档分区，在线分片 P99 延迟保持在 15ms 以内。",
        ),
        # T_02 (Topic B: 前端暗黑模式 CSS 色板) turns 4..5
        (
            "另外换个话题聊聊前端 UI 深色主题暗黑模式 CSS 变量色板设计：主背景 #0f172a，高亮蓝 #38bdf8。",
            "建议定义 --bg-surface: #0f172a 与 --accent-sky: #38bdf8，卡片描边使用 rgba(148,163,184,0.16)。",
        ),
        (
            "那这套深色主题暗黑模式 CSS 变量在低亮度屏幕上怎么保证 WCAG AA 4.5:1 对比度？",
            "正文前景使用 #e2e8f0，禁用态使用 #64748b，确保深色主题文本对比度均大于 4.5:1。",
        ),
        # Jump back to T_01 (Topic A) turns 6..7
        (
            "回到前面的 PostgreSQL sharding 分库分表与 Seata AT 方案，order_id 的 shard_key 路由雪花算法占几位？",
            "PostgreSQL sharding 分库分表的 order_id 沿用 10 位 shard_key 路由槽位配合雪花算法机器位。",
        ),
        (
            "那 PostgreSQL sharding 分库分表雪花算法节点 ID 在 Kubernetes 重启时如何避免冲突？",
            "利用 StatefulSet 有序 Pod 编号配合 etcd 租约抢占 PostgreSQL sharding work_id。",
        ),
        # Turn 8 keeps hot window non-empty and triggers archiving 1..7 at watermark=8
        (
            "最后确认下灰度发布窗口定在周四凌晨 02:00 没问题吧？",
            "确认周四凌晨 02:00 开启灰度发布窗口，并提前做好全链路压测预案。",
        ),
    ]
    for i, (u, a) in enumerate(dialogue, 1):
        c = PluginContext(session_key=sk, user_input=u)
        stm.apply(c, cfg)
        res = stm.after_run(c, a, cfg)
        if i == 8:
            assert res["compacted"] == 7 and res["archived_watermark_seq"] == 7, res

    idx, turns, _, _ = stm._load(sk)
    topics = idx["topics"]
    assert len(topics) >= 2, topics
    t1 = next(t for t in topics if "sharding" in (t["title"] + " " + " ".join(t["anchors"])).lower())
    t2 = next(t for t in topics if t["topic_id"] != t1["topic_id"])
    assert t1["spans"] == [[1, 3], [6, 7]], f"A→B→A 回跳 spans 未合并成功: {t1}"
    assert t2["spans"] == [[4, 5]], f"Topic B spans 异常: {t2}"

    # 校验超长单轮（第 9 轮）在 Zone C 热历史自动折叠，且可通过 offset 分片读全
    long_sql = ("CREATE TABLE order_shard_p0 (order_id BIGINT PRIMARY KEY, payload TEXT); " * 55) + "SECRET_TAIL_MARKER_9981"
    c9 = PluginContext(session_key=sk, user_input="请给出完整的分片建表 SQL 脚本，越详细越好。")
    stm.after_run(c9, long_sql, {**cfg, "high_watermark_turns": 20})

    c10 = PluginContext(session_key=sk, user_input="帮我看一下刚刚生成的建表脚本尾部")
    stm.apply(c10, {**cfg, "high_watermark_turns": 20})
    hot_blob = "\n".join(m["content"] for m in (c10.hot_history or []))
    assert "中间已折叠" in hot_blob and "9:offset=" in hot_blob, f"超长单轮未折叠: {hot_blob[:400]}"
    assert "第 #8 轮" not in hot_blob or "02:00" in hot_blob
    assert "pg-prod-master" not in hot_blob and "15ms" not in hot_blob, "已归档轮次不应再残留 Zone C 热历史"

    # 按建议 offset 逐步翻页读完第 9 轮全部原文，必须完整找回尾部标记
    recovered_parts = []
    cur_range = "9:offset=0"
    for _ in range(8):
        out = stm.execute_tool("recall_short_term_memory", {"turn_range": cur_range, "max_tokens": 500}, session_key=sk, config=cfg)
        recovered_parts.append(out)
        if "[已读完本轮全部内容]" in out:
            break
        import re
        m = re.search(r'turn_range="(9:offset=\d+)"', out)
        assert m, f"未返回下一分片游标: {out}"
        cur_range = m.group(1)
    full_recovered = "\n".join(recovered_parts)
    assert "SECRET_TAIL_MARKER_9981" in full_recovered, "分片阅读未能完整恢复超长单轮尾部内容"
    print(f"✓ [Assertion 3] 连续主题聚拢、A→B→A 回跳合并 ({t1['spans']})、热窗口裁剪与超长轮折叠分片读取通过")


def _start_mock_llm_server():
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            prompt = ((body.get("messages") or [{}])[-1].get("content") or "")

            if "会话短期记忆主题切分引擎" in prompt:
                ops = []
                import re
                m_rng = re.search(r"待归档轮次 \(#(\d+)~#(\d+)\)", prompt)
                s_seq = int(m_rng.group(1)) if m_rng else 1
                e_seq = int(m_rng.group(2)) if m_rng else s_seq
                for line in prompt.splitlines():
                    m_ln = re.match(r"^#(\d+)\s*\|\s*用户:\s*(.+)$", line.strip())
                    if not m_ln:
                        continue
                    seq = int(m_ln.group(1))
                    txt = m_ln.group(2)
                    if "Kafka KRaft" in txt:
                        ops.append({
                            "op": "CREATE_TOPIC",
                            "topic_id": "",
                            "target_topic_id": "",
                            "spans": [[seq, seq]],
                            "title": "Kafka KRaft 流式架构",
                            "summary": "支付队列彻底改用 Kafka KRaft 流式分区架构，启用 acks=all。",
                            "anchors": ["Kafka", "KRaft", "acks=all"],
                            "reason": "新Kafka方案",
                            "status_after": "OPEN",
                        })
                    elif "Redis 单机" in txt:
                        ops.append({
                            "op": "CREATE_TOPIC",
                            "topic_id": "",
                            "target_topic_id": "",
                            "spans": [[seq, seq]],
                            "title": "Redis 单机缓存方案",
                            "summary": "缓存方案使用 Redis 单机实例 6379。",
                            "anchors": ["Redis", "6379"],
                            "reason": "",
                            "status_after": "CLOSED",
                        })
                    elif "深色主题" in txt or "前端配色" in txt:
                        if "【已有历史主题】" in prompt and "T_02" in prompt:
                            ops.append({
                                "op": "APPEND_OPEN",
                                "topic_id": "T_02",
                                "target_topic_id": "T_02",
                                "spans": [[seq, seq]],
                                "title": "前端深色主题配色",
                                "summary": "前端主背景 #0f172a，高亮 #38bdf8。",
                                "anchors": ["#0f172a", "#38bdf8"],
                                "reason": "",
                                "status_after": "OPEN",
                            })
                        else:
                            ops.append({
                                "op": "CREATE_TOPIC",
                                "topic_id": "",
                                "target_topic_id": "",
                                "spans": [[seq, seq]],
                                "title": "前端深色主题配色",
                                "summary": "前端深色主题配色 #0f172a。",
                                "anchors": ["#0f172a", "UI"],
                                "reason": "",
                                "status_after": "OPEN",
                            })
                    elif "RabbitMQ" in txt and "刚才作废" not in txt:
                        ops.append({
                            "op": "CREATE_TOPIC",
                            "topic_id": "",
                            "target_topic_id": "",
                            "spans": [[seq, seq]],
                            "title": "RabbitMQ 死信队列方案",
                            "summary": "RabbitMQ 死信队列端口 5672，orders.dlx。",
                            "anchors": ["RabbitMQ", "5672", "orders.dlx"],
                            "reason": "",
                            "status_after": "CLOSED",
                        })
                    else:
                        ops.append({
                            "op": "CREATE_TOPIC",
                            "topic_id": "",
                            "target_topic_id": "",
                            "spans": [[seq, seq]],
                            "title": f"第{seq}轮回顾记录",
                            "summary": txt[:80],
                            "anchors": [],
                            "reason": "",
                            "status_after": "OPEN" if seq == e_seq else "CLOSED",
                        })
                reply = json.dumps({"updated_rolling_state": "", "operations": ops}, ensure_ascii=False)
            elif "明确下达新决策" in prompt:
                latest_block = prompt.split("【最新第#", 1)[-1] if "【最新第#" in prompt else prompt
                if "刚才作废" in latest_block or "原端口多少" in latest_block:
                    verdict = {
                        "action": "NONE",
                        "target_topic_id": "",
                        "reason": "用户只是回顾提问历史作废方案，非新废弃指令",
                        "new_anchors": [],
                        "updated_rolling_state": "",
                    }
                elif "退回最初第一版 RabbitMQ" in latest_block:
                    verdict = {
                        "action": "REVERT",
                        "target_topic_id": "T_01",
                        "reason": "用户宣布退回最初第一版 RabbitMQ T_01 方案",
                        "new_anchors": [],
                        "updated_rolling_state": "已恢复使用第一版 RabbitMQ 方案 T_01",
                    }
                elif "保留 Kafka KRaft" in latest_block and "12 个" in latest_block:
                    verdict = {
                        "action": "PATCH",
                        "target_topic_id": "T_03",
                        "reason": "保留 Kafka KRaft 主架构，分区数改 12 个、保留期 30 天",
                        "new_anchors": ["12 个", "30 天"],
                        "updated_rolling_state": "Kafka KRaft 分区数局部调整为 12 个、保留 30 天",
                    }
                elif "RabbitMQ 死信队列方案全部作废推翻" in latest_block:
                    verdict = {
                        "action": "SUPERSEDE",
                        "target_topic_id": "T_01",
                        "reason": "作废 RabbitMQ，彻底改用 Kafka KRaft",
                        "new_anchors": [],
                        "updated_rolling_state": "已作废 RabbitMQ(T_01)，改用 Kafka KRaft 流式架构",
                    }
                elif "推翻之前的 Redis 单机方案" in latest_block:
                    verdict = {
                        "action": "SUPERSEDE",
                        "target_topic_id": "T_01",
                        "reason": "作废 Redis 单机方案，改用 Dragonfly 集群",
                        "new_anchors": [],
                        "updated_rolling_state": "已作废 Redis(T_01)，改用 Dragonfly 集群",
                    }
                else:
                    verdict = {"action": "NONE", "target_topic_id": "", "reason": "", "new_anchors": [], "updated_rolling_state": ""}
                reply = json.dumps(verdict, ensure_ascii=False)
            else:
                reply = '{"action":"NONE"}'

            resp = json.dumps({"choices": [{"message": {"content": reply}}]}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    port = srv.server_address[1]
    return srv, f"http://127.0.0.1:{port}"


def assert_4_four_line_supersede_defense(storage_dir: Path):
    stm = ShortTermMemoryPlugin()

    # ── 4A. 严格安全边界验证：LLM 不可用 / llm_segment=False 时，绝不通过规则匹配打作废/补丁/恢复标签 ──
    sk_safe = "safe-bot:no_llm"
    cfg_no_llm = {"high_watermark_turns": 2, "min_hot_turns": 1, "llm_segment": False}
    stm.after_run(PluginContext(session_key=sk_safe, user_input="异步任务决定采用 RabbitMQ 死信队列方案，监听端口 5672。"), "已确定 RabbitMQ 5672。", cfg_no_llm)
    res_no_llm_hot = stm.after_run(
        PluginContext(session_key=sk_safe, user_input="算了，之前的 RabbitMQ 死信队列方案全部作废推翻，彻底改用 Kafka！"),
        "明白，改用 Kafka。",
        {"high_watermark_turns": 20, "min_hot_turns": 1, "llm_segment": True, "llm_base_url": ""},
    )
    assert res_no_llm_hot["negation_hook"] is None, f"LLM 不可用时禁止规则越权打标签: {res_no_llm_hot}"
    # 即使随后满水位走确定性兜底归档，所有主题也必须保持 ACTIVE
    stm.after_run(PluginContext(session_key=sk_safe, user_input="Kafka 分区先设 6 个。"), "好的，6 个分区。", cfg_no_llm)
    idx_safe, _, _, _ = stm._load(sk_safe)
    assert idx_safe["topics"] and all(t["validity"] == "ACTIVE" for t in idx_safe["topics"]), idx_safe["topics"]

    # ── 4B. LLM 唯一裁判完整闭环 + 第6轮“回顾提问不误伤无关主题”回归验证 ──
    mock_srv, mock_url = _start_mock_llm_server()
    try:
        sk = "def-bot:s_def"
        cfg_llm_compact = {
            "high_watermark_turns": 3,
            "min_hot_turns": 1,
            "llm_segment": True,
            "llm_base_url": mock_url,
            "llm_api_key": "mock-key",
            "llm_model": "mock-llm",
        }
        cfg_llm_no_compact = {**cfg_llm_compact, "high_watermark_turns": 20, "min_hot_turns": 2}

        # 建立 T_01 (RabbitMQ 5672) 与 T_02 (前端深色主题 #0f172a)，第 3 轮触发前 2 轮归档
        stm.after_run(PluginContext(session_key=sk, user_input="异步任务决定采用 RabbitMQ 死信队列方案，监听端口 5672，交换机 orders.dlx。"), "已确定 RabbitMQ（5672 / orders.dlx）。", cfg_llm_compact)
        stm.after_run(PluginContext(session_key=sk, user_input="另外换个话题记一下前端深色主题配色：#0f172a。"), "收到，前端深色主题主背景 #0f172a。", cfg_llm_compact)
        stm.after_run(PluginContext(session_key=sk, user_input="接着补充前端深色主题按钮高亮色采用 #38bdf8。"), "收到，高亮色 #38bdf8。", cfg_llm_compact)

        # 第 4 轮在未触发压缩前推翻 RabbitMQ → LLM 实时轻钩子标记 T_01 为 SUPERSEDED (PENDING_HOT)
        c4 = PluginContext(session_key=sk, user_input="算了，之前定的 RabbitMQ 死信队列方案全部作废推翻，彻底改用 Kafka KRaft 流式分区架构！")
        res4 = stm.after_run(c4, "明白，彻底作废 RabbitMQ，改用 Kafka KRaft 流式架构，初始 6 个分区。", cfg_llm_no_compact)
        assert res4["compacted"] == 0, "此时不应触发压缩"
        assert res4["negation_hook"] == {"hook_action": "SUPERSEDE", "target": "T_01", "mode": "llm"}, res4

        c4_view = PluginContext(session_key=sk, user_input="确认新队列架构")
        stm.apply(c4_view, cfg_llm_no_compact)
        assert "❌[已废弃 → 已被 第#4轮新方案 替代]" in c4_view.injected_system, c4_view.injected_system

        # 直接按 topic_id 召回 T_01 → 第四道防线红牌封条
        warn_recall = stm.execute_tool("recall_short_term_memory", {"topic_id": "T_01"}, session_key=sk, config=cfg_llm_no_compact)
        assert warn_recall.startswith("====================================================================\n🚨【严重时序警告：已废弃方案 (SUPERSEDED)】"), warn_recall
        assert "orders.dlx" in warn_recall

        # 第 5 轮回归用例（复现实测第 6 轮现场）：仅剩 T_02 一个 ACTIVE 主题，用户问“刚才作废掉的第一版旧方案端口原本是多少？”
        # LLM 返回 action="NONE" 后必须直接退出，严禁再掉落规则兜底误伤无关的 T_02！
        c5_retro = PluginContext(session_key=sk, user_input="另外顺便告诉我刚才作废掉的第一版旧方案 RabbitMQ 端口原本是多少？")
        res5 = stm.after_run(c5_retro, "旧版第一版 RabbitMQ 端口为 5672。", cfg_llm_no_compact)
        assert res5["negation_hook"] is None, f"LLM 返回 NONE 后不应触发任何误标: {res5}"
        idx_mid, _, _, _ = stm._load(sk)
        t2_mid = next(t for t in idx_mid["topics"] if t["topic_id"] == "T_02")
        assert t2_mid["validity"] == "ACTIVE", f"T_02 不应被回顾问句误标为废弃: {t2_mid}"

        # 第 6 轮触发压缩，检验 PENDING_HOT 自动回填为 Kafka KRaft 正式主题 T_03
        c6 = PluginContext(session_key=sk, user_input="Kafka KRaft 架构启用 acks=all，默认分区 6 个。")
        res6 = stm.after_run(c6, "已为 Kafka KRaft 配置 acks=all。", {**cfg_llm_compact, "high_watermark_turns": 4, "min_hot_turns": 1})
        assert res6["compacted"] >= 1, res6
        idx, _, _, _ = stm._load(sk)
        t1 = next(t for t in idx["topics"] if t["topic_id"] == "T_01")
        t_kafka = next(t for t in idx["topics"] if "Kafka" in (t["title"] + t["summary"]))
        assert t1["validity"] == "SUPERSEDED" and t1["superseded_by"]["topic_id"] == t_kafka["topic_id"], t1

        # 第三道防线：常规混合检索优先命中有效 Kafka KRaft，追溯提问可豁免召回旧版
        normal_search = stm.execute_tool("recall_short_term_memory", {"query": "异步队列消息架构方案参数"}, session_key=sk, config=cfg_llm_no_compact)
        assert "Kafka KRaft" in normal_search, normal_search
        retro_search = stm.execute_tool("recall_short_term_memory", {"query": "之前作废的旧方案 RabbitMQ 第一版端口是什么"}, session_key=sk, config=cfg_llm_no_compact)
        assert "5672" in retro_search and "🚨【严重时序警告：已废弃方案 (SUPERSEDED)】" in retro_search, retro_search

        # PARTIAL_PATCHED 局部修订（LLM 裁决）+ 读取旧轮次自动强制附带补丁原文
        c7 = PluginContext(session_key=sk, user_input="保留 Kafka KRaft 流式架构其余不变，把分区数调成 12 个，保留期改成 30 天。")
        res7 = stm.after_run(c7, "收到，已将 Kafka KRaft 分区数局部调整为 12 个、保留期 30 天。", cfg_llm_no_compact)
        assert res7["negation_hook"] == {"hook_action": "PATCH", "target": t_kafka["topic_id"], "mode": "llm"}, res7
        c7_view = PluginContext(session_key=sk, user_input="查看目录状态")
        stm.apply(c7_view, cfg_llm_no_compact)
        assert "🔄[局部修订" in c7_view.injected_system, c7_view.injected_system

        patched_recall = stm.execute_tool("recall_short_term_memory", {"turn_range": "4"}, session_key=sk, config=cfg_llm_no_compact)
        assert "🔄【自动附带后续局部修订补丁（以此最新修改为准！）】" in patched_recall, patched_recall
        assert "12 个" in patched_recall and "30 天" in patched_recall, patched_recall

        # REVERT 撤回废除状态（LLM 裁决）
        c8 = PluginContext(session_key=sk, user_input="算了，压测不过还是退回最初第一版 RabbitMQ 方案 T_01 吧。")
        res8 = stm.after_run(c8, "好的，已撤回废弃状态，恢复使用第一版 RabbitMQ T_01 方案。", cfg_llm_no_compact)
        assert res8["negation_hook"] == {"hook_action": "REVERT", "target": "T_01", "mode": "llm"}, res8
        idx2, _, _, _ = stm._load(sk)
        t1_after = next(t for t in idx2["topics"] if t["topic_id"] == "T_01")
        tk_after = next(t for t in idx2["topics"] if t["topic_id"] == t_kafka["topic_id"])
        assert t1_after["validity"] == "ACTIVE" and tk_after["validity"] == "SUPERSEDED", (t1_after, tk_after)

        # Node Cordis 侧双向验证：1)无LLM不做风险标记 2)有LLM按JSON裁决且返回NONE时不误伤T_02
        kernel_uri = CORDIS_KERNEL_PATH.resolve().as_uri()
        stm_uri = STM_NODE_ENTRY.resolve().as_uri()
        res_node_def = _run_node(f"""
import fs from 'node:fs';
import path from 'node:path';
import {{ createHostContext, runWaterfall }} from {json.dumps(kernel_uri)};
import {{ apply }} from {json.dumps(stm_uri)};

const storageDir = {json.dumps(str(storage_dir))};
// A. 无 LLM 时绝不做作废标记
const hostNoLlm = createHostContext({{ agentScope: 'safe-node-bot', pluginKey: 'memory_short_term', storageDir }});
const cfgNoLlm = {{ high_watermark_turns: 2, min_hot_turns: 1, llm_segment: false, embedding_provider: 'hashing', rerank_provider: 'hashing' }};
apply(hostNoLlm.ctx, cfgNoLlm);
await hostNoLlm.waitReady();
const afterNoLlm = hostNoLlm.listeners.get('agent/after-llm') || [];
await runWaterfall(afterNoLlm, {{ user_input: '缓存使用 Redis 单机 6379。', answer: '确定 Redis。', context: {{ session_key: 'safe-node-bot:s1' }} }});
await runWaterfall(afterNoLlm, {{ user_input: '算了，之前的 Redis 方案全部作废推翻！', answer: '已作废。', context: {{ session_key: 'safe-node-bot:s1' }} }});
await runWaterfall(afterNoLlm, {{ user_input: '继续讨论新缓存。', answer: '继续。', context: {{ session_key: 'safe-node-bot:s1' }} }});
const safeIdx = JSON.parse(fs.readFileSync(path.join(storageDir, 'safe-node-bot', 'memory_short_term', 'idx_s1.json'), 'utf-8'));

// B. LLM 主导裁决 + NONE 不跌落误标 T_02
const cfgLlmCompact = {{
  high_watermark_turns: 3, min_hot_turns: 1, llm_segment: true,
  llm_base_url: {json.dumps(mock_url)}, llm_api_key: 'mock-key', llm_model: 'mock-llm',
  embedding_provider: 'hashing', rerank_provider: 'hashing',
}};
const cfgLlmHot = {{ ...cfgLlmCompact, high_watermark_turns: 20 }};
const hostC = createHostContext({{ agentScope: 'def-node-bot', pluginKey: 'memory_short_term', storageDir }});
apply(hostC.ctx, cfgLlmCompact);
await hostC.waitReady();
const afterC = hostC.listeners.get('agent/after-llm') || [];
await runWaterfall(afterC, {{ user_input: '缓存方案使用 Redis 单机实例 6379。', answer: '已确定 Redis 单机 6379。', context: {{ session_key: 'def-node-bot:s2' }} }});
await runWaterfall(afterC, {{ user_input: '另外换个话题确定前端配色 #0f172a。', answer: '已定 #0f172a。', context: {{ session_key: 'def-node-bot:s2' }} }});
await runWaterfall(afterC, {{ user_input: '补充前端高亮 #38bdf8。', answer: '已补充 #38bdf8。', context: {{ session_key: 'def-node-bot:s2' }} }});

const host = createHostContext({{ agentScope: 'def-node-bot', pluginKey: 'memory_short_term', storageDir }});
apply(host.ctx, cfgLlmHot);
await host.waitReady();
const afterHot = host.listeners.get('agent/after-llm') || [];
const a4 = await runWaterfall(afterHot, {{
  user_input: '算了，推翻之前的 Redis 单机方案，全部作废改用 Dragonfly 集群！',
  answer: '已作废 Redis，改用 Dragonfly 集群。',
  context: {{ session_key: 'def-node-bot:s2' }},
}});
const a5Retro = await runWaterfall(afterHot, {{
  user_input: '另外顺便问下刚才作废掉的 Redis 原端口多少？',
  answer: '原端口是 6379。',
  context: {{ session_key: 'def-node-bot:s2' }},
}});
const secs = await host.systemPrompt.assemble({{ session_key: 'def-node-bot:s2' }});
const tool = host.tools.find((t) => t.name === 'recall_short_term_memory');
const warnRecall = await tool.execute({{ topic_id: 'T_01' }}, {{ context: {{ session_key: 'def-node-bot:s2' }} }});
const nodeIdx = JSON.parse(fs.readFileSync(path.join(storageDir, 'def-node-bot', 'memory_short_term', 'idx_s2.json'), 'utf-8'));
console.log(JSON.stringify({{ safeIdx, a4, a5Retro, secs, warnRecall, nodeIdx }}));
""")
        assert all(t["validity"] == "ACTIVE" for t in res_node_def["safeIdx"]["topics"]), res_node_def["safeIdx"]
        assert res_node_def["a4"]["plugin_trace"]["negation_hook"] == {"hook_action": "SUPERSEDE", "target": "T_01", "mode": "llm"}, res_node_def["a4"]
        assert res_node_def["a5Retro"]["plugin_trace"]["negation_hook"] is None, res_node_def["a5Retro"]
        t2_node = next(t for t in res_node_def["nodeIdx"]["topics"] if t["topic_id"] == "T_02")
        assert t2_node["validity"] == "ACTIVE", f"Node 侧 T_02 被误标: {t2_node}"
        assert "❌[已废弃" in res_node_def["secs"][0]["text"], res_node_def["secs"]
        assert "🚨【严重时序警告：已废弃方案 (SUPERSEDED)】" in res_node_def["warnRecall"], res_node_def["warnRecall"]
        print("✓ [Assertion 4] 纯 LLM 决策作废、无 LLM 安全零动作、防第6轮误标回归与四道防线双端全部通过")
    finally:
        mock_srv.shutdown()


def assert_5_zone_d_split_subtopic_lru_and_cleanup():
    stm = ShortTermMemoryPlugin()
    sk = "scale-bot:s_scale"
    cfg = {
        "high_watermark_turns": 6,
        "min_hot_turns": 1,
        "topic_split_turns": 3,  # 测试配置下 >=4 至少触发 3 轮分卷（代码中 max(4, topic_split_turns)）
        "topic_split_tokens": 20000,
        "index_max_active_rows": 5,
        "llm_segment": False,
    }

    # 1) 测试 Zone D 阅后即焚：tool_digest 仅保存工具调用轻量摘要，召回正文不回写 hot_history / turns.user_content
    for i in range(1, 7):
        u = f"第{i}轮继续讨论 MySQL InnoDB B+树索引调优与缓冲池 innodb_buffer_pool_size 参数优化。"
        a = f"第{i}轮建议保持 innodb_buffer_pool_size 占物理内存 70%，联合索引遵循最左前缀匹配。"
        c = PluginContext(
            session_key=sk,
            user_input=u,
            tool_digest=[{"tool": "recall_short_term_memory", "args": {"turn_range": "1"}, "summary": f"recalled 300 chars turn={i}"}],
        )
        stm.apply(c, cfg)
        stm.after_run(c, a, cfg)

    idx, turns, _, _ = stm._load(sk)
    sub_topics = [t for t in idx["topics"] if "_p" in t["topic_id"]]
    assert sub_topics and sub_topics[0]["parent_topic_id"] == "T_01", f"超长主题未自动分卷 _p2: {idx['topics']}"
    assert turns[0]["tool_digest"][0]["tool"] == "recall_short_term_memory"
    assert "工具调取结果" not in json.dumps(turns[0], ensure_ascii=False)

    # 2) 测试 LRU 视图折叠（超过 index_max_active_rows=5 个 CLOSED 主题）
    sk_lru = "lru-bot:s_lru"
    idx_lru, turns_lru, idx_p, turns_p = stm._load(sk_lru)
    idx_lru["topics"] = [
        {
            "topic_id": f"T_{i:02d}",
            "parent_topic_id": None,
            "title": f"历史议题{i}",
            "spans": [[i, i]],
            "turn_count": 1,
            "total_tokens": 120,
            "summary": f"主题{i}讨论结论",
            "anchors": [f"锚点{i}"],
            "archive_status": "CLOSED",
            "validity": "ACTIVE",
            "superseded_by": None,
            "patches": [],
            "last_hit_seq": i,
            "centroid_vec": [],
            "vec_model": "hashing",
            "created_ts": 1000 + i,
            "updated_ts": 1000 + i,
        }
        for i in range(1, 9)
    ]
    turns_lru = [
        {
            "turn_seq": i,
            "user_content": f"议题{i}提问：确认密钥 KEY_VAL_{i}",
            "assistant_content": f"议题{i}回答：KEY_VAL_{i} 已生效。",
            "tool_digest": [],
            "token_count": 40,
            "topic_id": f"T_{i:02d}",
            "is_archived": True,
            "vec": [],
            "vec_model": "hashing",
            "ts": 1000 + i,
        }
        for i in range(1, 9)
    ]
    idx_lru["last_turn_seq"] = 8
    idx_lru["archived_watermark_seq"] = 8
    bp._atomic_write_json(idx_p, idx_lru)
    bp._atomic_write_json(turns_p, turns_lru)

    c_lru = PluginContext(session_key=sk_lru, user_input="查看索引折叠")
    stm.apply(c_lru, cfg)
    assert "[早期归档 T_01, T_02, T_03" in c_lru.injected_system, f"LRU 视图折叠未生效: {c_lru.injected_system}"
    # 即使被视图折叠，直接传 topic_id="T_01" 仍能 100% 召回原文
    folded_recall = stm.execute_tool("recall_short_term_memory", {"topic_id": "T_01"}, session_key=sk_lru, config=cfg)
    assert "KEY_VAL_1" in folded_recall, folded_recall

    # 3) 会话清理：delete_stm_session_storage 同时物理清理 idx 與 turns 文件
    idx_before, turns_before = bp._stm_paths("lru-bot", "s_lru")
    assert idx_before.exists() and turns_before.exists()
    deleted = delete_stm_session_storage(sk_lru)
    assert deleted is True and not idx_before.exists() and not turns_before.exists()
    print("✓ [Assertion 5] Zone D 阅后即焚、SPLIT_SUBTOPIC (_p2)、LRU 视图折叠与会话清理通过")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="aws_stm_e2e_"))
    storage_dir = tmp / "plugin-storage"
    prev_env = {
        k: os.environ.get(k)
        for k in ("AWS_ARTIFACTS_DIR", "AWS_PLUGIN_STORAGE_DIR", "AWS_EMBEDDING_PROVIDER", "AWS_RERANK_PROVIDER", "AWS_ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
    }
    try:
        os.environ["AWS_ARTIFACTS_DIR"] = str(tmp)
        os.environ["AWS_PLUGIN_STORAGE_DIR"] = str(storage_dir)
        os.environ["AWS_EMBEDDING_PROVIDER"] = "hashing"
        os.environ["AWS_RERANK_PROVIDER"] = "hashing"
        os.environ["AWS_ANTHROPIC_AUTH_TOKEN"] = ""
        os.environ["ANTHROPIC_API_KEY"] = ""

        assert_1_plugin_structure_and_manifest()
        assert_2_node_python_shared_storage(storage_dir)
        assert_3_spans_jump_hot_window_and_long_turn()
        assert_4_four_line_supersede_defense(storage_dir)
        assert_5_zone_d_split_subtopic_lru_and_cleanup()
        print("PASS-SHORT-TERM-MEMORY ✓")
    finally:
        for k, v in prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
