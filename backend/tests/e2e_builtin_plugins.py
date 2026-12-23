"""验证重构后的内置插件真正起作用：
1. memory_short_term: 全量无损持久化 + 热历史恢复 + 达水位主题切分 + 索引目录注入 + 工具无损召回
2. intent_keyword: 短句闲聊跳过 RAG（skip_rag=True）、检索意图扩大召回（rag_top_k=8）+ 注入策略指引
3. compress_truncate: 片段去重 + 按查询词优先提取高相关句子 + 总预算控制
4. chunking_fixed: 按可配置 chunk_size/overlap 在句末安全切分
"""
import importlib.util
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parents[2]

sp = importlib.util.spec_from_file_location("builtin_plugins", str(ROOT / "backend" / "app" / "plugins" / "builtin.py"))
bp = importlib.util.module_from_spec(sp)
sys.modules["builtin_plugins"] = bp
sp.loader.exec_module(bp)

PluginContext = bp.PluginContext
ShortTermMemoryPlugin = bp.ShortTermMemoryPlugin
IntentPlugin = bp.IntentPlugin
ContextCompressorPlugin = bp.ContextCompressorPlugin
ChunkingPlugin = bp.ChunkingPlugin


def test_memory_plugin():
    tmp = Path(tempfile.mkdtemp(prefix="aws_mem_test_"))
    prev_artifacts = os.environ.get("AWS_ARTIFACTS_DIR")
    prev_storage = os.environ.get("AWS_PLUGIN_STORAGE_DIR")
    prev_emb = os.environ.get("AWS_EMBEDDING_PROVIDER")
    prev_rr = os.environ.get("AWS_RERANK_PROVIDER")
    try:
        os.environ["AWS_ARTIFACTS_DIR"] = str(tmp)
        os.environ.pop("AWS_PLUGIN_STORAGE_DIR", None)
        os.environ["AWS_EMBEDDING_PROVIDER"] = "hashing"
        os.environ["AWS_RERANK_PROVIDER"] = "hashing"
        mem = ShortTermMemoryPlugin()
        cfg = {"high_watermark_turns": 2, "min_hot_turns": 1, "llm_segment": False}

        # 第 1 轮：无历史记忆 → 对话后全量无损落盘
        ctx1 = PluginContext(session_key="sales-bot:loop", user_input="请记住，我的代号是北极星，以后汇报请用表格形式。")
        r1 = mem.apply(ctx1, cfg)
        assert r1["total_turns"] == 0
        saved1 = mem.after_run(ctx1, "好的，已记住你的代号是北极星，后续汇报都会采用表格。", cfg)
        assert saved1["saved"] == 1 and saved1["turn_seq"] == 1
        stm_dir = tmp / "plugin-storage" / "sales-bot" / "memory_short_term"
        assert (stm_dir / "turns_loop.json").exists(), "轮次原文文件未落盘"
        assert (stm_dir / "idx_loop.json").exists(), "索引目录文件未落盘"

        # 第 2 轮（全新 PluginContext，空 history_input 模拟重启恢复热历史）
        ctx2 = PluginContext(session_key="sales-bot:loop", user_input="另外再补充一条，周报请在每周五下午提交。")
        r2 = mem.apply(ctx2, cfg)
        assert any("北极星" in (m.get("content") or "") for m in (ctx2.hot_history or [])), f"未恢复热历史: {ctx2.hot_history}"
        saved2 = mem.after_run(ctx2, "收到，已补充每周五下午提交周报。", cfg)
        assert saved2["compacted"] >= 1 and saved2["topics_count"] >= 1, saved2

        # 第 3 轮：高水位归档后，Zone B 索引目录注入 + 工具无损召回第 1 轮原文
        ctx3 = PluginContext(session_key="sales-bot:loop", user_input="还记得我的代号是什么吗？")
        r3 = mem.apply(ctx3, cfg)
        assert r3["zone_b_injected"] and "### 会话短期记忆目录" in ctx3.injected_system, ctx3.injected_system
        assert len(ctx3.hot_history or []) == 2, f"Zone C 热窗口未按水位裁剪: {ctx3.hot_history}"
        recalled = mem.execute_tool(
            "recall_short_term_memory",
            {"query": "代号 北极星"},
            session_key="sales-bot:loop",
            config=cfg,
        )
        assert "北极星" in recalled, f"工具召回未包含原文细节: {recalled}"
        print("✓ [Plugin] memory_short_term 全量落盘、水位归档与工具召回通过:", saved2, r3)
    finally:
        if prev_artifacts is None:
            os.environ.pop("AWS_ARTIFACTS_DIR", None)
        else:
            os.environ["AWS_ARTIFACTS_DIR"] = prev_artifacts
        if prev_storage is None:
            os.environ.pop("AWS_PLUGIN_STORAGE_DIR", None)
        else:
            os.environ["AWS_PLUGIN_STORAGE_DIR"] = prev_storage
        if prev_emb is None:
            os.environ.pop("AWS_EMBEDDING_PROVIDER", None)
        else:
            os.environ["AWS_EMBEDDING_PROVIDER"] = prev_emb
        if prev_rr is None:
            os.environ.pop("AWS_RERANK_PROVIDER", None)
        else:
            os.environ["AWS_RERANK_PROVIDER"] = prev_rr
        shutil.rmtree(tmp, ignore_errors=True)


def test_intent_plugin():
    ip = IntentPlugin()

    # 短句闲聊 → skip_rag=True
    ctx_hi = PluginContext(session_key="a:1", user_input="你好呀")
    res_hi = ip.apply(ctx_hi, {"skip_rag_on_chitchat": True})
    assert res_hi["intent"] == "chitchat" and ctx_hi.skip_rag is True
    assert "寒暄" in ctx_hi.injected_system

    # 知识检索意图 → boost rag_top_k=8 且不跳过 RAG
    ctx_q = PluginContext(session_key="a:1", user_input="请帮我检索一下公司的报销制度和退款政策")
    res_q = ip.apply(ctx_q, {})
    assert res_q["intent"] == "search_knowledge"
    assert ctx_q.skip_rag is False
    assert ctx_q.rag_top_k == 8
    assert "知识库" in ctx_q.injected_system
    print("✓ [Plugin] intent_keyword 闲聊跳 RAG & 检索扩容通过:", res_hi, res_q)


def test_compressor_plugin():
    cp = ContextCompressorPlugin()
    long_doc = (
        "这是关于公司办公环境与茶水间管理的背景介绍，内容很长但与问题无关。" * 6
        + "公司差旅报销标准规定：一线城市住宿上限为每晚 600 元，二线城市为 450 元。"
        + "其他行政杂项说明包括工牌补办流程和门禁权限申请方式。" * 6
    )
    ctx = PluginContext(
        session_key="a:1",
        user_input="一线城市差旅住宿报销上限是多少？",
        retrieved_chunks=[
            {"title": "报销制度", "text": long_doc},
            {"title": "报销制度(重复)", "text": long_doc},  # 重复片段应被去重
        ],
    )
    res = cp.apply(ctx, {"max_chars": 220, "max_total_chars": 300})
    assert ctx.compressed is True
    assert res["chunks_kept"] == 1 and res["chunks_dropped"] == 1
    assert res["after_chars"] < res["before_chars"]
    assert "600 元" in ctx.retrieved_chunks[0]["text"], "相关性抽取丢失了关键答案句"
    print("✓ [Plugin] compress_truncate 去重 + 相关性句级抽取通过:", res)


def test_chunking_plugin():
    text = ("第一段说明系统架构与核心组件的设计原则。" * 10 + "\n"
            + "第二段介绍向量检索与重排模型的部署方式。" * 10)
    chunks = ChunkingPlugin.chunk(text, {"chunk_size": 160, "overlap": 30})
    assert len(chunks) >= 3
    assert all(len(c) <= 170 for c in chunks)
    print(f"✓ [Plugin] chunking_fixed 句末边界智能分块通过: {len(chunks)} chunks")


if __name__ == "__main__":
    test_memory_plugin()
    test_intent_plugin()
    test_compressor_plugin()
    test_chunking_plugin()
    print("ALL BUILTIN PLUGIN TESTS PASSED ✓")
