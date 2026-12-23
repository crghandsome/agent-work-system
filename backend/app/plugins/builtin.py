"""内置插件实现（真实可用的生命周期中间件）。

核心扩展点插件：
1. ShortTermMemoryPlugin (`memory_short_term`, MemoryProvider)
   - 全量无损持久化当前会话对话轮次，并维护「页码/章节」两级主题索引表
   - 与 Node Cordis 共享 <ARTIFACTS_ROOT>/plugin-storage/<scope>/memory_short_term/{idx,turns}_<sid>.json
   - agent/pre-step：注入 Zone B 主题索引目录，并按归档水位裁剪 Zone C 热窗口（super-long 轮自动折叠）
   - agent/after-llm：无损落库轮次，执行否定词实时轻钩子，并在超水位时触发 7 算子主题切分与回跳合并
   - 工具 recall_short_term_memory：按 topic_id/turn_range 或会话内混合检索无损召回原文，附带废弃警告头与局部补丁自动拼接
2. IntentPlugin (`intent_keyword`, IntentRecognizer)
   - 识别 chitchat / search_knowledge / task_execute / summarize 及自定义规则
   - 真正驱动运行时行为：闲聊跳过无效 RAG、检索意图扩大召回 top_k、注入策略指引
3. ContextCompressorPlugin (`compress_truncate`, ContextCompressor)
   - 真正按总预算与查询相关度压缩：去重 + 按查询关键词优先提取高相关句子 + 句末边界截断
4. ChunkingPlugin (`chunking_fixed`, ChunkingStrategy，仅保留纯工具类供测试兼容)
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class PluginContext:
    """插件执行上下文：一次 Run 内共享，贯穿前置与后置钩子。"""

    session_key: str  # 记忆隔离键（如 <agent_name>:<session_id>）
    user_input: str = ""
    agent_id: str = ""
    run_id: str = ""
    retrieved_chunks: list[dict] = field(default_factory=list)  # RAG 命中
    memory: list[str] = field(default_factory=list)  # 召回的记忆条目
    intent: dict = field(default_factory=dict)  # 意图识别结果
    skill_instructions: list[str] = field(default_factory=list)
    injected_system: str = ""  # 插件注入的策略/系统指令
    # 短期记忆插件所需的上下文滑窗与工具摘要字段
    history_input: list[dict] = field(default_factory=list)
    hot_history: list[dict] | None = None
    tool_digest: list[dict] = field(default_factory=list)
    active_model: str = ""
    # 意图插件对后续流程的真实控制信号
    skip_rag: bool = False
    rag_top_k: int | None = None
    compressed: bool = False  # 是否已经过上下文压缩插件处理
    # Zone D 动态防爆压缩插件上下文（raw_user_input 供短期记忆无损落盘）
    raw_user_input: str = ""
    zone_d_user_view: str = ""
    zone_d_rag_view: str = ""
    zone_d_stats: dict = field(default_factory=dict)
    zone_d_budget: int = 0


def _extract_terms(text: str) -> set[str]:
    """轻量中英文词项提取（英文单词 + 中文 2-gram），用于记忆召回与句子相关性打分。"""
    s = (text or "").lower()
    en = set(re.findall(r"[a-z0-9_]{2,}", s))
    zh = {s[i:i + 2] for i in range(len(s) - 1)
          if "\u4e00" <= s[i] <= "\u9fff" and "\u4e00" <= s[i + 1] <= "\u9fff"}
    return en | zh


# ── 持久化记忆存储（线程安全 JSON + 原子写入，主备统一落盘 <ARTIFACTS_ROOT>/plugin-storage/<scope>/<pluginKey>/memories.json）──

_MEM_LOCK = threading.RLock()


def _safe_segment(raw: str, fallback: str = "default") -> str:
    s = re.sub(r"[^a-zA-Z0-9._\-\u4e00-\u9fff]", "_", str(raw or ""))[:80]
    return s if s and s not in (".", "..") else fallback


def _plugin_storage_root() -> Path:
    raw = os.environ.get("AWS_PLUGIN_STORAGE_DIR", "").strip()
    root = Path(raw) if raw else (Path(os.environ.get("AWS_ARTIFACTS_DIR", "/srv/data/artifacts")) / "plugin-storage")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _scoped_plugin_dir(scope: str, plugin_key: str = "memory_short_term") -> Path:
    d = _plugin_storage_root() / _safe_segment(scope, "default") / _safe_segment(plugin_key, "plugin")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        tmp.write_text(raw, encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        path.write_text(raw, encoding="utf-8")


def _read_json_list(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [it for it in data if isinstance(it, dict)] if isinstance(data, list) else []
    except Exception:
        return []


def _read_json_dict(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _cfg_or_env(cfg: dict, cfg_key: str, env_keys: tuple[str, ...], settings_attr: str = "", default: str = "") -> str:
    v = cfg.get(cfg_key) if isinstance(cfg, dict) else None
    if isinstance(v, str) and v.strip():
        return v.strip()
    for ek in env_keys:
        ev = os.environ.get(ek, "").strip()
        if ev:
            return ev
    if settings_attr:
        try:
            from ..config import get_settings

            sv = getattr(get_settings(), settings_attr, "")
            if isinstance(sv, str) and sv.strip():
                return sv.strip()
        except Exception:
            pass
    return default


def _post_json_simple(url: str, payload: dict, *, headers: dict | None = None, timeout: float = 4.0) -> object:
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    try:
        import httpx

        with httpx.Client(timeout=timeout, trust_env=False) as client:
            resp = client.post(url, json=payload, headers=req_headers)
            resp.raise_for_status()
            return resp.json()
    except ImportError:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace") or "{}")


def _fnv1a_32(text: str) -> int:
    h = 2166136261
    for b in text.encode("utf-8"):
        h ^= b
        h = (h * 16777619) & 0xFFFFFFFF
    return h


def _normalize_vec(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(float(x) * float(x) for x in vec))
    if norm <= 1e-12:
        return [0.0 for _ in vec]
    return [round(float(x) / norm, 5) for x in vec]


def _hash_embed_texts(texts: list[str], dim: int = 256) -> list[list[float]]:
    out: list[list[float]] = []
    for text in texts:
        s = str(text or "").lower()
        vec = [0.0] * dim
        tokens: list[str] = []
        tokens.extend(re.findall(r"[a-z0-9_]{2,}", s))
        cjk = [ch for ch in s if "\u4e00" <= ch <= "\u9fff"]
        tokens.extend(cjk)
        tokens.extend(s[i:i + 2] for i in range(len(s) - 1) if "\u4e00" <= s[i] <= "\u9fff" and "\u4e00" <= s[i + 1] <= "\u9fff")
        for tok in tokens:
            h = _fnv1a_32(tok)
            idx = h % dim
            sign = 1.0 if ((h >> 16) & 1) == 0 else -1.0
            vec[idx] += sign
        out.append(_normalize_vec(vec))
    return out


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(float(x) * float(y) for x, y in zip(a, b))
    na = math.sqrt(sum(float(x) * float(x) for x in a))
    nb = math.sqrt(sum(float(y) * float(y) for y in b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return dot / (na * nb)


def _embed_texts_for_memory(texts: list[str], cfg: dict) -> tuple[list[list[float]], str]:
    if not texts:
        return [], "hashing"
    api_base = _cfg_or_env(cfg, "embedding_api_base", ("AWS_EMBEDDING_API_BASE", "EMBEDDING_API_BASE"), "embedding_api_base", "")
    provider = _cfg_or_env(cfg, "embedding_provider", ("AWS_EMBEDDING_PROVIDER", "EMBEDDING_PROVIDER"), "embedding_provider", "")
    if not provider:
        provider = "tei" if api_base else "hashing"
    model_name = _cfg_or_env(cfg, "embedding_model", ("AWS_EMBEDDING_MODEL", "EMBEDDING_MODEL"), "embedding_model", "bge-m3") or "bge-m3"

    if provider in ("tei", "openai") and api_base:
        base = api_base.rstrip("/")
        try:
            if provider == "tei":
                data = _post_json_simple(f"{base}/embed", {"inputs": texts}, timeout=10.0)
                raw_vecs = data if isinstance(data, list) else []
            else:
                data = _post_json_simple(f"{base}/embeddings", {"model": model_name, "input": texts}, timeout=10.0)
                items = data.get("data", []) if isinstance(data, dict) else []
                raw_vecs = [it.get("embedding", it) if isinstance(it, dict) else it for it in items]
            if len(raw_vecs) == len(texts) and all(isinstance(v, list) and len(v) > 0 for v in raw_vecs):
                return [_normalize_vec([float(x) for x in v]) for v in raw_vecs], model_name
        except Exception:
            pass

    return _hash_embed_texts(texts, 256), "hashing"


def _rerank_for_memory(query: str, texts: list[str], cfg: dict) -> dict[int, float] | None:
    if not bool(cfg.get("use_rerank", True)) or len(texts) <= 1:
        return None
    api_base = _cfg_or_env(cfg, "rerank_api_base", ("AWS_RERANK_API_BASE", "RERANK_API_BASE"), "rerank_api_base", "")
    provider = _cfg_or_env(cfg, "rerank_provider", ("AWS_RERANK_PROVIDER", "RERANK_PROVIDER"), "rerank_provider", "")
    if not provider:
        provider = "tei" if api_base else "hashing"
    if provider == "hashing" or not api_base:
        return None
    model_name = _cfg_or_env(cfg, "rerank_model", ("AWS_RERANK_MODEL", "RERANK_MODEL"), "rerank_model", "bge-reranker-large") or "bge-reranker-large"
    base = api_base.rstrip("/")
    try:
        if provider == "tei":
            data = _post_json_simple(f"{base}/rerank", {"query": query, "texts": texts}, timeout=10.0)
            if isinstance(data, list):
                return {int(r["index"]): float(r["score"]) for r in data if isinstance(r, dict) and "index" in r}
        else:
            data = _post_json_simple(
                f"{base}/rerank",
                {"model": model_name, "query": query, "documents": texts},
                timeout=10.0,
            )
            results = data.get("results", []) if isinstance(data, dict) else []
            return {
                int(r["index"]): float(r.get("relevance_score", r.get("score", 0.0)))
                for r in results
                if isinstance(r, dict) and "index" in r
            }
    except Exception:
        return None
    return None


# ── 1. MemoryProvider: ShortTermMemoryPlugin（全量无损持久化 + 主题索引表 + 防旧方案污染 + 双模召回）──

_STM_SCHEMA_VERSION = 1
_STOPWORDS_ZH = {
    "我们", "你们", "他们", "这个", "那个", "什么", "怎么", "为什么", "可以", "应该",
    "需要", "如果", "就是", "还是", "或者", "以及", "因为", "所以", "但是", "然后",
    "已经", "现在", "目前", "问题", "方案", "进行", "使用", "实现", "一下", "一个",
    "没有", "不是", "这样", "那样", "这里", "那里", "觉得", "希望", "帮忙", "请问",
    "好的", "明白", "收到", "了解", "建议", "如下", "以下", "关于", "相关", "情况",
}
_NEGATION_FAST_RE = re.compile(
    r"(?:作废|推翻|算了|否定|否决|不要之前|取消刚才|改用|换成|改成|改为|调成|调整为|重新定|放弃|改回|退回|恢复|切回)"
)
_L1_CONTINUE_RE = re.compile(
    r"^(?:那|这|它|如果|要是|刚才|上面|前面|第[一二三四五六七八九十\d]+|继续|接着|再|还是|不对|报错|为什么|怎么会|按.*改)"
)
_L1_SHIFT_RE = re.compile(
    r"^(?:另外|顺便问|顺便说|换个话题|换个问题|不说这个|新问题|对了问个别的|题外话)"
)
_RETROSPECTIVE_QUERY_RE = re.compile(
    r"(?:旧版|第一版|初版|废弃|作废|否决|否定|之前为什么|原先|老方案|旧方案)"
)


def _split_session_key(session_key: str, agent_id: str = "") -> tuple[str, str]:
    raw = str(session_key or "").strip()
    if ":" in raw:
        scope, sid = raw.split(":", 1)
    else:
        scope, sid = raw, "default"
    scope = scope.strip() or str(agent_id or "default").strip() or "default"
    sid = sid.strip() or "default"
    return scope, sid


def _session_slug(session_id: str) -> str:
    s = _safe_segment(session_id, "default")
    if len(s) > 60:
        s = f"{s[:51]}_{_fnv1a_32(session_id):08x}"
    return s


def _stm_paths(scope: str, session_id: str, plugin_key: str = "memory_short_term") -> tuple[Path, Path]:
    d = _scoped_plugin_dir(scope, plugin_key)
    slug = _session_slug(session_id)
    return d / f"idx_{slug}.json", d / f"turns_{slug}.json"


def delete_stm_session_storage(session_key: str, plugin_key: str = "memory_short_term") -> bool:
    """删除指定会话的短期记忆持久化索引与轮次文件。"""
    scope, sid = _split_session_key(session_key)
    idx_p, turns_p = _stm_paths(scope, sid, plugin_key)
    removed = False
    with _MEM_LOCK:
        for p in (idx_p, turns_p):
            if p.exists():
                try:
                    p.unlink()
                    removed = True
                except Exception:
                    pass
    return removed


def _estimate_tokens(text: str) -> int:
    s = str(text or "")
    if not s:
        return 0
    cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    non_cjk = len(s) - cjk
    return max(1, int(round(cjk * 1.2 + non_cjk * 0.35)))


def _default_stm_idx(session_key: str) -> dict:
    return {
        "version": _STM_SCHEMA_VERSION,
        "session_key": session_key,
        "last_turn_seq": 0,
        "archived_watermark_seq": 0,
        "compaction_gen": 0,
        "rolling_state": "",
        "next_topic_num": 1,
        "topics": [],
    }


def _merge_spans(spans: list[list[int]]) -> list[list[int]]:
    clean = []
    for sp in spans or []:
        if isinstance(sp, (list, tuple)) and len(sp) >= 2:
            a, b = int(sp[0]), int(sp[1])
            clean.append([min(a, b), max(a, b)])
        elif isinstance(sp, int):
            clean.append([sp, sp])
    if not clean:
        return []
    clean.sort(key=lambda x: (x[0], x[1]))
    merged: list[list[int]] = [clean[0]]
    for a, b in clean[1:]:
        if a <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def _format_spans(spans: list[list[int]]) -> str:
    parts = []
    for a, b in _merge_spans(spans):
        parts.append(str(a) if a == b else f"{a}-{b}")
    return ", ".join(parts)


def _topic_contains_seq(topic: dict, seq: int) -> bool:
    return any(a <= seq <= b for a, b in (topic.get("spans") or []))


def _topic_max_seq(topic: dict) -> int:
    spans = topic.get("spans") or []
    return max((b for _, b in spans), default=0)


def _topic_seqs(topic: dict) -> list[int]:
    out: list[int] = []
    for a, b in _merge_spans(topic.get("spans") or []):
        out.extend(range(a, b + 1))
    return out


def _extract_anchors(texts: list[str], limit: int = 10) -> list[str]:
    joined = "\n".join(str(t or "") for t in texts)
    anchors: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        tok = tok.strip(".,;:：。，；（）()[]【】\"'`")
        if len(tok) < 2 or len(tok) > 40 or tok in _STOPWORDS_ZH:
            return
        low = tok.lower()
        if low in seen:
            return
        seen.add(low)
        anchors.append(tok)

    for m in re.findall(r"(?:[A-Za-z_][A-Za-z0-9_.\-/]{1,35}|\b\d+(?:\.\d+)?(?:s|ms|m|h|k|w|表|个|次|天|元|%)\b|\b\d{4,5}\b)", joined):
        _add(m)
    freq: dict[str, int] = {}
    for seg in re.split(r"[\s，,。.！？!?；;：:、（）()\[\]【】\"'`]+", joined):
        seg = seg.strip()
        if 2 <= len(seg) <= 8 and any("\u4e00" <= c <= "\u9fff" for c in seg) and seg not in _STOPWORDS_ZH:
            freq[seg] = freq.get(seg, 0) + 1
    for seg, _cnt in sorted(freq.items(), key=lambda kv: (-kv[1], -len(kv[0]))):
        _add(seg)
        if len(anchors) >= limit:
            break
    return anchors[:limit]


def _average_vecs(vecs: list[list[float]]) -> list[float]:
    valid = [v for v in vecs if isinstance(v, list) and v]
    if not valid:
        return []
    dim = len(valid[0])
    aligned = [v for v in valid if len(v) == dim]
    if not aligned:
        return []
    acc = [0.0] * dim
    for v in aligned:
        for i, x in enumerate(v):
            acc[i] += float(x)
    return _normalize_vec(acc)


def _fold_long_message(text: str, turn_seq: int, preview_tokens: int) -> str:
    s = str(text or "")
    if _estimate_tokens(s) <= preview_tokens:
        return s
    head_chars = min(max(300, len(s) // 3), 1800)
    tail_chars = min(max(300, len(s) // 3), 1800)
    if head_chars + tail_chars >= len(s):
        return s
    return (
        f"{s[:head_chars]}\n\n"
        f"... [第 #{turn_seq} 轮消息较长，中间已折叠；如需完整阅读请调用 "
        f"`recall_short_term_memory(turn_range=\"{turn_seq}:offset={head_chars}\")`] ...\n\n"
        f"{s[-tail_chars:]}"
    )


def _format_superseded_ref(sb: dict | None) -> str:
    if not isinstance(sb, dict) or not sb:
        return "后续新方案"
    tid = str(sb.get("topic_id") or "").strip()
    turns = sb.get("turns") or []
    t_str = ""
    if isinstance(turns, list) and turns:
        t_str = f"{turns[0]}-{turns[-1]}" if len(turns) > 1 else str(turns[0])
    if tid == "PENDING_HOT":
        return f"第#{t_str or '?'}轮新方案"
    if tid and t_str:
        return f"{tid}(#{t_str})"
    return tid or (f"第#{t_str}轮" if t_str else "后续新方案")


def _render_zone_b(idx: dict, cfg: dict) -> str:
    topics = list(idx.get("topics") or [])
    rolling = str(idx.get("rolling_state") or "").strip()
    if not topics and not rolling:
        return ""

    max_active = max(5, int(cfg.get("index_max_active_rows", 30)))
    folded_topics: list[dict] = []
    active_topics = topics
    if len(topics) > max_active:
        open_ids = {t["topic_id"] for t in topics if t.get("archive_status") == "OPEN"}
        closed = [t for t in topics if t["topic_id"] not in open_ids]
        closed_sorted = sorted(
            closed,
            key=lambda x: (int(x.get("last_hit_seq", 0)), _topic_max_seq(x)),
            reverse=True,
        )
        keep_closed_n = max(0, max_active - len(open_ids))
        keep_ids = open_ids | {t["topic_id"] for t in closed_sorted[:keep_closed_n]}
        active_topics = [t for t in topics if t["topic_id"] in keep_ids]
        folded_topics = [t for t in topics if t["topic_id"] not in keep_ids]

    lines: list[str] = []
    if folded_topics:
        f_ids = ", ".join(t["topic_id"] for t in folded_topics[:8])
        if len(folded_topics) > 8:
            f_ids += f" 等共{len(folded_topics)}个"
        f_spans = _format_spans([sp for t in folded_topics for sp in (t.get("spans") or [])])
        f_titles = "、".join(f"{t['title']}({t['topic_id']})" for t in folded_topics[:4])
        f_anchors: list[str] = []
        for t in folded_topics:
            for a in (t.get("anchors") or []):
                if a not in f_anchors:
                    f_anchors.append(a)
                if len(f_anchors) >= 8:
                    break
            if len(f_anchors) >= 8:
                break
        lines.append(
            f"- [早期归档 {f_ids}] turns: {f_spans} | 涵盖：{f_titles}（传对应 T_xx 或 query 仍可调取原文） | 核心锚点: {', '.join(f_anchors) or '无'}"
        )

    for t in active_topics:
        val = t.get("validity", "ACTIVE")
        if val == "SUPERSEDED":
            ref = _format_superseded_ref(t.get("superseded_by"))
            badge = f"❌[已废弃 → 已被 {ref} 替代] "
        elif val == "PARTIAL_PATCHED":
            p_turns = ",".join(f"#{p.get('turn')}" for p in (t.get("patches") or []) if p.get("turn"))
            badge = f"🔄[局部修订 → 补丁见 {p_turns or '后续轮次'}] "
        else:
            badge = "✅[当前生效] "
        cont = " *延续中*" if t.get("archive_status") == "OPEN" else ""
        tk = int(t.get("total_tokens") or 0)
        tk_str = f"~{tk / 1000.0:.1f}k tk" if tk >= 100 else f"~{tk} tk"
        anchors_str = ", ".join(str(a) for a in (t.get("anchors") or [])[:10]) or "无"
        lines.append(
            f"- [{t['topic_id']}] turns: {_format_spans(t.get('spans') or [])} ({tk_str}){cont} | "
            f"{badge}{t.get('title', '')} | {t.get('summary', '')} | 锚点: {anchors_str}"
        )

    return (
        "### 会话短期记忆目录（全量历史原文已无损持久化）\n"
        f"【当前全局主线】{rolling or '继续推进当前会话任务'}\n\n"
        "【历史主题索引表】格式：[主题ID] 轮次区间 (原文体量) | 有效性状态与标题 | 核心结论摘要 | 关键锚点词\n"
        + "\n".join(lines)
        + "\n\n【记忆裁决与调取铁律】\n"
        "1. 时序裁决铁律：下方「近期活动原话」优先级最高 > 全局主线 > `✅[当前生效]`大轮次号索引 > 旧轮次记录。"
        "前后冲突时无条件以最新轮次为准；严禁采用标有 `❌[已废弃]` 的旧方案（除非用户明确要求回顾历史）。\n"
        "2. 细节调取铁律：上方索引仅作目录导航，**严禁仅凭摘要脑补未写明的具体代码、字段清单、精确数值或报错原文**。"
        "凡涉及历史细节，必须先调用 `recall_short_term_memory` 核实原文！"
    )


def _llm_json_call(prompt: str, cfg: dict, max_tokens: int = 800, timeout: float = 12.0) -> dict | None:
    def _try_one(b_url: str, tok: str, mdl: str) -> dict | None:
        if not b_url or not tok or not mdl:
            return None
        try:
            data = _post_json_simple(
                f"{b_url.rstrip('/')}/chat/completions",
                {"model": mdl, "messages": [{"role": "user", "content": prompt}], "max_tokens": max_tokens},
                headers={"Authorization": f"Bearer {tok}"},
                timeout=timeout,
            )
            raw = ((data.get("choices") or [{}])[0].get("message", {}).get("content", "") if isinstance(data, dict) else "") or ""
            if "[mock-llm]" in raw:
                return None
            raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
            s_idx, e_idx = raw.find("{"), raw.rfind("}")
            if s_idx >= 0 and e_idx > s_idx:
                parsed = json.loads(raw[s_idx:e_idx + 1])
                return parsed if isinstance(parsed, dict) else None
        except Exception:
            pass
        return None

    cfg_d = cfg if isinstance(cfg, dict) else {}
    # 测试隔离：当调用方显式传入 llm_base_url 时，严格只调用该地址，不回退外部/插件运行时
    if "llm_base_url" in cfg_d:
        token = _cfg_or_env(cfg_d, "llm_api_key", ("AWS_ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN"), "anthropic_auth_token", "")
        model = _cfg_or_env(cfg_d, "llm_model", ("AWS_ANTHROPIC_MODEL", "ANTHROPIC_MODEL"), "anthropic_model", "MiniMax-M3.1-Flash")
        return _try_one(str(cfg_d.get("llm_base_url") or "").strip(), token, model)

    rt_url = _cfg_or_env(cfg_d, "plugin_runtime_url", ("AWS_PLUGIN_RUNTIME_URL", "PLUGIN_RUNTIME_URL"), "plugin_runtime_url", "").strip()
    active_m = str(cfg_d.get("_active_model") or "").strip()
    if "/" in active_m and rt_url:
        hit = _try_one(f"{rt_url.rstrip('/')}/llm/v1", "dsh-plugin-runtime", active_m)
        if hit is not None:
            return hit

    base_url = _cfg_or_env(cfg_d, "llm_base_url", ("AWS_ANTHROPIC_BASE_URL", "ANTHROPIC_BASE_URL"), "anthropic_base_url", "")
    token = _cfg_or_env(cfg_d, "llm_api_key", ("AWS_ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN"), "anthropic_auth_token", "")
    model = _cfg_or_env(cfg_d, "llm_model", ("AWS_ANTHROPIC_MODEL", "ANTHROPIC_MODEL"), "anthropic_model", "MiniMax-M3.1-Flash")
    hit = _try_one(base_url, token, model)
    if hit is not None:
        return hit

    if rt_url:
        try:
            models_url = f"{rt_url.rstrip('/')}/llm/models"
            try:
                import httpx

                with httpx.Client(timeout=3.0, trust_env=False) as client:
                    m_data = client.get(models_url).json()
            except ImportError:
                with urllib.request.urlopen(models_url, timeout=3.0) as resp:
                    m_data = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
            m_list = [m for m in (m_data.get("models") or []) if isinstance(m, dict) and m.get("id")]
            picked = ""
            for pref in ("minimax-m4", "deepseek-v4.1-flash", "glm-5.3-flash"):
                cand = next((str(m["id"]) for m in m_list if pref in str(m["id"]).lower()), "")
                if cand:
                    picked = cand
                    break
            if not picked and m_list:
                picked = str(m_list[0]["id"])
            if picked and picked != active_m:
                return _try_one(f"{rt_url.rstrip('/')}/llm/v1", "dsh-plugin-runtime", picked)
        except Exception:
            pass
    return None


class ShortTermMemoryPlugin:
    key = "memory_short_term"
    display_name = "短期记忆（全量主题索引）"
    extension_point = "MemoryProvider"
    slot_semantics = "single"
    default_config = {
        "high_watermark_tokens": 24000,
        "high_watermark_turns": 28,
        "low_watermark_tokens": 8000,
        "min_hot_turns": 8,
        "topic_split_tokens": 4500,
        "topic_split_turns": 15,
        "index_max_active_rows": 30,
        "recall_default_max_tokens": 4000,
        "single_turn_preview_tokens": 6000,
        "superseded_weight": 0.20,
        "cohesion_high": 0.62,
        "cohesion_low": 0.36,
        "llm_segment": True,
        "negation_fast_hook": True,
    }
    config_schema = {
        "high_watermark_tokens": {"type": "int", "default": 24000},
        "high_watermark_turns": {"type": "int", "default": 28},
        "low_watermark_tokens": {"type": "int", "default": 8000},
        "min_hot_turns": {"type": "int", "default": 8},
        "topic_split_tokens": {"type": "int", "default": 4500},
        "topic_split_turns": {"type": "int", "default": 15},
        "index_max_active_rows": {"type": "int", "default": 30},
        "recall_default_max_tokens": {"type": "int", "default": 4000},
        "single_turn_preview_tokens": {"type": "int", "default": 6000},
        "superseded_weight": {"type": "float", "default": 0.20},
        "cohesion_high": {"type": "float", "default": 0.62},
        "cohesion_low": {"type": "float", "default": 0.36},
        "llm_segment": {"type": "bool", "default": True},
        "negation_fast_hook": {"type": "bool", "default": True},
    }

    @staticmethod
    def get_tools() -> list[dict]:
        return [{
            "name": "recall_short_term_memory",
            "description": (
                "从当前会话的全量短期记忆库中无损调取已归档或超长折叠的历史对话原文。"
                "当需要核实早期对话的具体代码、字段约定、精确数值、报错栈或用户顺口提过的细节时必须调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic_id": {"type": "string", "description": "按短期记忆索引表中的主题编号调取（如 'T_02'）。"},
                    "turn_range": {"type": "string", "description": "可选，指定精确轮次区间（如 '9-14'、'12' 或超长轮分段 '12:offset=1500'）。"},
                    "query": {"type": "string", "description": "可选，关键词或语义搜索词，用于在不确定主题或查找细枝末节时混合检索。"},
                    "max_tokens": {"type": "integer", "description": "单次返回原文最大 Token 预算，默认 4000，硬上限 8000。"},
                },
            },
        }]

    def _load(self, session_key: str, agent_id: str = "") -> tuple[dict, list[dict], Path, Path]:
        scope, sid = _split_session_key(session_key, agent_id)
        idx_p, turns_p = _stm_paths(scope, sid, self.key)
        idx = _read_json_dict(idx_p)
        if not idx or "topics" not in idx:
            idx = _default_stm_idx(session_key or f"{scope}:{sid}")
        turns = _read_json_list(turns_p)
        return idx, turns, idx_p, turns_p

    @staticmethod
    def _pair_history_messages(history_msgs: list[dict]) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        pending_user: str | None = None
        for m in history_msgs or []:
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            content = str(m.get("content") or "")
            if not content:
                continue
            if role == "user":
                if pending_user is not None:
                    pairs.append((pending_user, ""))
                pending_user = content
            elif role == "assistant":
                if pending_user is not None:
                    pairs.append((pending_user, content))
                    pending_user = None
        if pending_user is not None:
            pairs.append((pending_user, ""))
        return pairs

    @staticmethod
    def _build_hot_history(turns: list[dict], watermark: int, preview_tokens: int) -> list[dict]:
        hot: list[dict] = []
        for t in sorted(turns, key=lambda x: int(x.get("turn_seq", 0))):
            seq = int(t.get("turn_seq", 0))
            if seq <= watermark:
                continue
            u = _fold_long_message(t.get("user_content", ""), seq, preview_tokens)
            a = _fold_long_message(t.get("assistant_content", ""), seq, preview_tokens)
            if u:
                hot.append({"role": "user", "content": u})
            if a:
                hot.append({"role": "assistant", "content": a})
        return hot

    def apply(self, ctx: PluginContext, config: dict) -> dict:
        cfg = {**self.default_config, **(config or {})}
        preview_tokens = max(500, int(cfg.get("single_turn_preview_tokens", 6000)))
        scope, sid = _split_session_key(ctx.session_key, ctx.agent_id)
        with _MEM_LOCK:
            idx, turns, idx_p, turns_p = self._load(ctx.session_key, ctx.agent_id)
            hist_in = list(getattr(ctx, "history_input", None) or [])
            if not turns and hist_in:
                pairs = self._pair_history_messages(hist_in)
                if pairs:
                    turn_texts = [f"问：{u[:300]}\n答：{a[:250]}" for u, a in pairs]
                    vecs, v_model = _embed_texts_for_memory(turn_texts, cfg)
                    now = int(time.time())
                    for seq_i, ((u, a), vec) in enumerate(zip(pairs, vecs), 1):
                        turns.append({
                            "turn_seq": seq_i,
                            "user_content": u,
                            "assistant_content": a,
                            "tool_digest": [],
                            "token_count": _estimate_tokens(u) + _estimate_tokens(a),
                            "topic_id": None,
                            "is_archived": False,
                            "vec": vec,
                            "vec_model": v_model,
                            "ts": now,
                        })
                    idx["last_turn_seq"] = len(pairs)
                    _atomic_write_json(turns_p, turns)
                    _atomic_write_json(idx_p, idx)

        zone_b = _render_zone_b(idx, cfg)
        if zone_b and "### 会话短期记忆目录" not in (ctx.injected_system or ""):
            ctx.injected_system = f"{ctx.injected_system}\n\n{zone_b}".strip() if ctx.injected_system else zone_b

        watermark = int(idx.get("archived_watermark_seq") or 0)
        has_long_unarchived = any(
            int(t.get("turn_seq", 0)) > watermark and int(t.get("token_count", 0)) > preview_tokens
            for t in turns
        )
        if watermark > 0 or (turns and not getattr(ctx, "history_input", None)) or has_long_unarchived:
            ctx.hot_history = self._build_hot_history(turns, watermark, preview_tokens)

        return {
            "scope": scope,
            "session_id": sid,
            "topics_count": len(idx.get("topics") or []),
            "total_turns": len(turns),
            "archived_watermark_seq": watermark,
            "hot_turns": sum(1 for t in turns if int(t.get("turn_seq", 0)) > watermark),
            "zone_b_injected": bool(zone_b),
        }

    def _run_negation_fast_hook(self, idx: dict, new_turn: dict, cfg: dict) -> dict | None:
        """纯 LLM 驱动的否定词实时轻钩子：仅由 LLM 裁决 SUPERSEDE/PATCH/REVERT；LLM 不可用或返回 NONE 时不做任何高风险状态修改。"""
        topics = idx.get("topics") or []
        if not topics or not bool(cfg.get("llm_segment", True)):
            return None
        user_text = str(new_turn.get("user_content") or "").strip()
        ans_text = str(new_turn.get("assistant_content") or "").strip()
        seq = int(new_turn.get("turn_seq") or 0)
        if not user_text or not _NEGATION_FAST_RE.search(user_text):
            return None

        compact_topics = "\n".join(
            f"- {t['topic_id']} [{t.get('validity', 'ACTIVE')}] {t['title']} | {t['summary']} | 锚点:{t.get('anchors', [])}"
            for t in topics[-20:]
        )
        prompt = (
            "判断用户最新发言是否正在【明确下达新决策】来彻底推翻(SUPERSEDE)、局部修改参数(PATCH)或退回恢复(REVERT)【已有主题】中的某项方案。\n"
            "重要铁律：\n"
            "1. 如果用户只是在【提问、回顾、核对或引用】过去已经作废或已有的旧方案（例如「刚才作废掉的旧方案端口是多少？」），属于查询回顾而非新的废弃决定，必须返回 action=\"NONE\"！\n"
            "2. 无冲突、涉及尚未归档的新话题、或语义不确定时，必须返回 action=\"NONE\"。\n"
            "3. 仅当确凿无疑且目标主题完全匹配时，才可返回 SUPERSEDE / PATCH / REVERT；其中 SUPERSEDE/PATCH 只能作用于 [ACTIVE]/[PARTIAL_PATCHED] 主题，REVERT 只能作用于 [SUPERSEDED] 主题。\n"
            "严格输出 JSON：{\"action\":\"NONE|SUPERSEDE|PATCH|REVERT\",\"target_topic_id\":\"T_xx\","
            "\"reason\":\"简述原因\",\"new_anchors\":[],\"updated_rolling_state\":\"\"}\n"
            f"【已有主题】\n{compact_topics}\n"
            f"【最新第#{seq}轮】\n用户：{user_text[:400]}\n助手：{ans_text[:250]}"
        )
        verdict = _llm_json_call(prompt, cfg, max_tokens=280, timeout=6.0)
        if not verdict or verdict.get("action") not in ("SUPERSEDE", "PATCH", "REVERT"):
            return None

        tid = str(verdict.get("target_topic_id") or "").strip()
        target = next((t for t in topics if t["topic_id"] == tid), None)
        if target is None:
            return None

        act = str(verdict["action"])
        cur_val = str(target.get("validity") or "ACTIVE")
        if act == "REVERT" and cur_val != "SUPERSEDED":
            return None
        if act in ("SUPERSEDE", "PATCH") and cur_val not in ("ACTIVE", "PARTIAL_PATCHED"):
            return None

        reason = str(verdict.get("reason") or user_text[:100]).strip()
        if act == "REVERT":
            self._apply_revert(idx, target, seq, reason)
        elif act == "PATCH":
            extra_anc = [str(a) for a in (verdict.get("new_anchors") or []) if a]
            self._apply_patch(target, seq, reason, extra_anc or _extract_anchors([user_text, ans_text], 5))
        else:
            self._apply_supersede(target, "PENDING_HOT", [seq], reason)

        if verdict.get("updated_rolling_state"):
            idx["rolling_state"] = str(verdict["updated_rolling_state"])[:250]
        else:
            idx["rolling_state"] = f"第#{seq}轮更新：{user_text[:180]}"
        return {"hook_action": act, "target": tid, "mode": "llm"}

    @staticmethod
    def _apply_supersede(target: dict, by_topic_id: str, turns: list[int], reason: str) -> None:
        target["validity"] = "SUPERSEDED"
        target["superseded_by"] = {
            "topic_id": by_topic_id,
            "turns": list(turns),
            "reason": reason[:160],
        }
        target["updated_ts"] = int(time.time())

    @staticmethod
    def _apply_patch(target: dict, seq: int, note: str, new_anchors: list[str]) -> None:
        target["validity"] = "PARTIAL_PATCHED"
        patches = list(target.get("patches") or [])
        if not any(p.get("turn") == seq for p in patches):
            patches.append({"turn": seq, "note": note[:140]})
        target["patches"] = patches
        tag = f"第#{seq}轮修订："
        if tag not in (target.get("summary") or ""):
            target["summary"] = f"{(target.get('summary') or '').rstrip('。；;')}；{tag}{note[:65]}"[:180]
        merged_anc = list(new_anchors or [])
        for a in (target.get("anchors") or []):
            if a not in merged_anc:
                merged_anc.append(a)
        target["anchors"] = merged_anc[:10]
        target["updated_ts"] = int(time.time())

    @staticmethod
    def _apply_revert(idx: dict, restored: dict, seq: int, reason: str) -> None:
        old_sb = restored.get("superseded_by") or {}
        replacing_tid = old_sb.get("topic_id") if isinstance(old_sb, dict) else ""
        restored["validity"] = "ACTIVE"
        restored["superseded_by"] = None
        restored["last_hit_seq"] = seq
        restored["updated_ts"] = int(time.time())
        if replacing_tid and replacing_tid != "PENDING_HOT":
            rep = next((t for t in idx.get("topics") or [] if t["topic_id"] == replacing_tid), None)
            if rep and rep["topic_id"] != restored["topic_id"]:
                ShortTermMemoryPlugin._apply_supersede(rep, restored["topic_id"], [seq], reason)

    @staticmethod
    def _alloc_topic_id(idx: dict, parent_id: str | None = None) -> str:
        topics = idx.get("topics") or []
        if parent_id:
            root = parent_id.split("_p")[0]
            existing_subs = [t["topic_id"] for t in topics if t["topic_id"] == root or t["topic_id"].startswith(f"{root}_p")]
            n = len(existing_subs) + 1
            cand = f"{root}_p{n}"
            used = {t["topic_id"] for t in topics}
            while cand in used:
                n += 1
                cand = f"{root}_p{n}"
            return cand
        num = int(idx.get("next_topic_num") or 1)
        used = {t["topic_id"] for t in topics}
        while f"T_{num:02d}" in used:
            num += 1
        idx["next_topic_num"] = num + 1
        return f"T_{num:02d}"

    @staticmethod
    def _refresh_topic_stats(topic: dict, turns_by_seq: dict[int, dict]) -> None:
        topic["spans"] = _merge_spans(topic.get("spans") or [])
        seqs = _topic_seqs(topic)
        t_objs = [turns_by_seq[s] for s in seqs if s in turns_by_seq]
        topic["turn_count"] = len(seqs)
        topic["total_tokens"] = sum(int(x.get("token_count", 0)) for x in t_objs)
        if t_objs:
            topic["last_hit_seq"] = max(int(topic.get("last_hit_seq") or 0), seqs[-1])
            vecs = [x.get("vec") for x in t_objs if isinstance(x.get("vec"), list) and x.get("vec")]
            if vecs:
                topic["centroid_vec"] = _average_vecs(vecs)
                topic["vec_model"] = t_objs[-1].get("vec_model") or topic.get("vec_model") or "hashing"

    @staticmethod
    def _backfill_pending_supersede(idx: dict) -> None:
        topics = idx.get("topics") or []
        for t in topics:
            sb = t.get("superseded_by")
            if isinstance(sb, dict) and sb.get("topic_id") == "PENDING_HOT":
                sb_turns = sb.get("turns") or []
                for seq in sb_turns:
                    owner = next((o for o in topics if _topic_contains_seq(o, int(seq)) and o["topic_id"] != t["topic_id"]), None)
                    if owner:
                        sb["topic_id"] = owner["topic_id"]
                        break

    def _deterministic_segment_batch(
        self, idx: dict, turns_by_seq: dict[int, dict], batch_turns: list[dict], cfg: dict
    ) -> list[dict]:
        """确定性三级漏斗切分引擎（L1指代规则 + L2双边向量质心内聚 + 历史回跳扫描 + 超长分卷 + 7算子支持）。"""
        topics: list[dict] = idx["topics"]
        split_turns = max(4, int(cfg.get("topic_split_turns", 15)))
        split_tokens = max(800, int(cfg.get("topic_split_tokens", 4500)))
        co_high = float(cfg.get("cohesion_high", 0.62))
        co_low = float(cfg.get("cohesion_low", 0.36))
        now = int(time.time())

        def _get_open() -> dict | None:
            for t in reversed(topics):
                if t.get("archive_status") == "OPEN":
                    return t
            return None

        def _close_open() -> None:
            op = _get_open()
            if op:
                op["archive_status"] = "CLOSED"

        def _create_topic_with_turn(t_obj: dict, parent_id: str | None = None, custom_title: str = "") -> dict:
            _close_open()
            tid = self._alloc_topic_id(idx, parent_id=parent_id)
            u = str(t_obj.get("user_content") or "").strip()
            a = str(t_obj.get("assistant_content") or "").strip()
            seq = int(t_obj["turn_seq"])
            title = custom_title or re.sub(r"^(?:请问|帮我|我想|现在|另外|顺便问下?|算了[,，]?)", "", u)[:18].strip("，。！？ ") or f"议题{tid}"
            if parent_id:
                parent = next((p for p in topics if p["topic_id"] == parent_id), None)
                base_t = (parent["title"] if parent else title).split(" (续")[0][:13]
                title = f"{base_t} (续{tid.split('_p')[-1]})"
            summary = f"探讨{u[:48]}；结论：{a[:60]}".strip("；")
            new_t = {
                "topic_id": tid,
                "parent_topic_id": parent_id.split("_p")[0] if parent_id else None,
                "title": title[:18],
                "spans": [[seq, seq]],
                "turn_count": 1,
                "total_tokens": int(t_obj.get("token_count") or 0),
                "summary": summary[:160],
                "anchors": _extract_anchors([u, a], 10),
                "archive_status": "OPEN",
                "validity": "ACTIVE",
                "superseded_by": None,
                "patches": [],
                "last_hit_seq": seq,
                "centroid_vec": list(t_obj.get("vec") or []),
                "vec_model": t_obj.get("vec_model") or "hashing",
                "created_ts": now,
                "updated_ts": now,
            }
            topics.append(new_t)
            t_obj["topic_id"] = tid
            return new_t

        def _append_to_topic(target: dict, t_obj: dict) -> dict:
            seq = int(t_obj["turn_seq"])
            cur_turns = int(target.get("turn_count") or 0)
            cur_tokens = int(target.get("total_tokens") or 0)
            if cur_turns >= split_turns or (cur_tokens + int(t_obj.get("token_count") or 0)) > split_tokens:
                return _create_topic_with_turn(t_obj, parent_id=target.get("parent_topic_id") or target["topic_id"])
            _close_open()
            target["archive_status"] = "OPEN"
            target["spans"] = _merge_spans([*(target.get("spans") or []), [seq, seq]])
            t_obj["topic_id"] = target["topic_id"]
            u = str(t_obj.get("user_content") or "").strip()
            a = str(t_obj.get("assistant_content") or "").strip()
            new_anc = _extract_anchors([u, a], 6)
            merged_anc = list(target.get("anchors") or [])
            for anc in new_anc:
                if anc not in merged_anc:
                    merged_anc.append(anc)
            target["anchors"] = merged_anc[:10]
            if a and len(target.get("summary") or "") < 120:
                target["summary"] = f"{target['summary'].rstrip('。；;')}；补充：{a[:48]}"[:160]
            target["updated_ts"] = now
            self._refresh_topic_stats(target, turns_by_seq)
            return target

        prev_turn: dict | None = None
        if batch_turns:
            first_seq = int(batch_turns[0]["turn_seq"])
            prev_turn = turns_by_seq.get(first_seq - 1)

        for t_obj in batch_turns:
            seq = int(t_obj["turn_seq"])
            u = str(t_obj.get("user_content") or "").strip()
            a = str(t_obj.get("assistant_content") or "").strip()
            v_cur = t_obj.get("vec") or []
            v_model = t_obj.get("vec_model") or "hashing"
            cur_open = _get_open()
            # 安全兜底边界：LLM 不可用时仅做无损章节聚拢与归档（全部保持 ACTIVE），严禁通过规则匹配打 SUPERSEDE/PATCH/REVERT 状态标签。

            if cur_open is None:
                _create_topic_with_turn(t_obj)
                prev_turn = t_obj
                continue

            dt = abs(int(t_obj.get("ts") or 0) - int((prev_turn or {}).get("ts") or t_obj.get("ts") or 0))
            explicit_shift = bool(_L1_SHIFT_RE.search(u)) or (dt > 3600)
            if not explicit_shift and len(u) < 35 and _L1_CONTINUE_RE.search(u) and dt < 300:
                _append_to_topic(cur_open, t_obj)
                prev_turn = t_obj
                continue

            v_prev = (prev_turn or {}).get("vec") or []
            c_open = cur_open.get("centroid_vec") or []
            sim_prev = _cosine(v_cur, v_prev) if (v_cur and v_prev and len(v_cur) == len(v_prev)) else 0.0
            sim_open = _cosine(v_cur, c_open) if (v_cur and c_open and len(v_cur) == len(c_open)) else 0.0
            cohesion = (0.4 * sim_prev + 0.6 * sim_open) if v_prev else sim_open

            cur_terms = _extract_terms(u + "\n" + a[:200])
            open_terms = _extract_terms(cur_open.get("title", "") + " " + " ".join(cur_open.get("anchors") or []))
            lex_ratio = len(cur_terms & open_terms) / max(1, min(len(open_terms), 6)) if open_terms else 0.0
            if v_model == "hashing":
                cohesion = max(cohesion, 0.55 * cohesion + 0.45 * min(1.0, lex_ratio * 1.4))

            if not explicit_shift and cohesion >= co_high:
                _append_to_topic(cur_open, t_obj)
                prev_turn = t_obj
                continue

            best_reopen: tuple[float, dict] | None = None
            closed_pool = [t for t in topics if t["topic_id"] != cur_open["topic_id"] and t.get("validity") != "SUPERSEDED"]
            for cand in closed_pool:
                c_vec = cand.get("centroid_vec") or []
                c_sim = _cosine(v_cur, c_vec) if (v_cur and c_vec and len(v_cur) == len(c_vec)) else 0.0
                cand_anc = {str(x).lower() for x in (cand.get("anchors") or []) if len(str(x)) >= 2}
                cand_terms = _extract_terms(cand.get("title", "") + " " + cand.get("summary", ""))
                hit_anc = sum(1 for x in cand_anc if x in (u + " " + a).lower())
                t_ov = len(cur_terms & cand_terms) / max(1, min(len(cand_terms), 5)) if cand_terms else 0.0
                reopen_score = c_sim + (0.20 * min(hit_anc, 2)) + (0.22 * t_ov if v_model == "hashing" else 0.08 * t_ov)
                threshold = 0.68 if v_model != "hashing" else 0.42
                if c_sim >= 0.68 or (reopen_score >= threshold and (hit_anc >= 1 or t_ov >= 0.25)):
                    if best_reopen is None or reopen_score > best_reopen[0]:
                        best_reopen = (reopen_score, cand)

            if best_reopen is not None:
                _append_to_topic(best_reopen[1], t_obj)
                prev_turn = t_obj
                continue

            if not explicit_shift and co_low <= cohesion < co_high:
                rr = _rerank_for_memory(f"{u}\n{a[:200]}", [cur_open.get("summary") or cur_open.get("title") or ""], cfg)
                rr_score = (rr or {}).get(0, 0.0)
                if rr_score >= 0.45 or lex_ratio >= 0.34:
                    _append_to_topic(cur_open, t_obj)
                    prev_turn = t_obj
                    continue

            _create_topic_with_turn(t_obj)
            prev_turn = t_obj

        for t_obj in batch_turns:
            t_obj["is_archived"] = True
        for t in topics:
            self._refresh_topic_stats(t, turns_by_seq)
        latest_t = topics[-1] if topics else None
        if latest_t and not idx.get("rolling_state"):
            idx["rolling_state"] = f"当前主线围绕「{latest_t['title']}」推进：{latest_t['summary'][:120]}"
        return topics

    def _llm_segment_batch(
        self, idx: dict, turns_by_seq: dict[int, dict], batch_turns: list[dict], cfg: dict
    ) -> bool:
        if not bool(cfg.get("llm_segment", True)):
            return False
        existing_compact = "\n".join(
            f"- {t['topic_id']} [{t.get('archive_status')}/{t.get('validity')}] spans={_format_spans(t.get('spans') or [])} "
            f"| {t['title']} | {t['summary']} | 锚点:{t.get('anchors', [])}"
            for t in (idx.get("topics") or [])[-25:]
        ) or "（暂无历史主题）"
        batch_fmt = "\n".join(
            f"#{t['turn_seq']} | 用户: {str(t.get('user_content', ''))[:380]} | "
            f"助手: {str(t.get('assistant_content', ''))[:280]}"
            for t in batch_turns
        )
        start_seq = batch_turns[0]["turn_seq"]
        end_seq = batch_turns[-1]["turn_seq"]
        prompt = (
            "你是会话短期记忆主题切分引擎。请将【待归档连续对话轮次】按同一议题切分或合并，并维护主题索引表。\n"
            "可用算子：APPEND_OPEN（延续末尾OPEN主题）、CREATE_TOPIC（新建主题）、REOPEN_MERGE（A→B→A回跳归入已有主题）、"
            "SPLIT_SUBTOPIC（单主题太长时分卷）、SUPERSEDE_TOPIC（彻底否定推翻旧主题并建新主题）、"
            "PATCH_TOPIC（局部修改旧主题参数）、REVERT_TOPIC（宣布退回恢复已废弃旧主题）。\n"
            "要求：\n"
            "1. 指代承接必须与前轮合并；\n"
            "2. 话题回跳必须用 REOPEN_MERGE 合并到已有 topic_id；\n"
            "3. summary 写清“问题+敲定结论/否决项”（60~120字）；anchors 提炼精确文件名/表名/字段/数值/错误码（5~10个）；\n"
            f"4. 必须覆盖 #{start_seq}~#{end_seq} 全部轮次。\n\n"
            f"【当前全局主线】{idx.get('rolling_state') or '无'}\n"
            f"【已有历史主题】\n{existing_compact}\n"
            f"【待归档轮次 (#{start_seq}~#{end_seq})】\n{batch_fmt}\n\n"
            "严格输出 JSON（不要 Markdown 代码块）：\n"
            "{\"updated_rolling_state\":\"...\",\"operations\":[{\"op\":\"CREATE_TOPIC\",\"topic_id\":\"\","
            "\"target_topic_id\":\"\",\"spans\":[[1,4]],\"title\":\"...\",\"summary\":\"...\","
            "\"anchors\":[\"...\"],\"reason\":\"\",\"status_after\":\"OPEN\"}]}"
        )
        res = _llm_json_call(prompt, cfg, max_tokens=1200, timeout=15.0)
        if not res or not isinstance(res.get("operations"), list) or not res["operations"]:
            return False

        topics = idx["topics"]
        batch_seqs = {int(t["turn_seq"]) for t in batch_turns}
        assigned_seqs: set[int] = set()
        now = int(time.time())

        def _parse_op_seqs(op_obj: dict) -> list[int]:
            out: list[int] = []
            for a, b in _merge_spans(op_obj.get("spans") or []):
                for s in range(a, b + 1):
                    if s in batch_seqs and s not in assigned_seqs:
                        out.append(s)
            return out

        for op_obj in res["operations"]:
            if not isinstance(op_obj, dict):
                continue
            op = str(op_obj.get("op") or "CREATE_TOPIC").upper()
            seqs = _parse_op_seqs(op_obj)
            tid = str(op_obj.get("topic_id") or "").strip()
            target_tid = str(op_obj.get("target_topic_id") or tid).strip()
            title = str(op_obj.get("title") or "").strip()[:18]
            summary = str(op_obj.get("summary") or "").strip()[:180]
            anchors = [str(a).strip() for a in (op_obj.get("anchors") or []) if str(a).strip()][:10]
            reason = str(op_obj.get("reason") or summary or "").strip()
            status_after = "OPEN" if str(op_obj.get("status_after") or "").upper() == "OPEN" else "CLOSED"

            if op == "REVERT_TOPIC":
                old_t = next((t for t in topics if t["topic_id"] == target_tid), None)
                if old_t:
                    self._apply_revert(idx, old_t, seqs[-1] if seqs else end_seq, reason)
                    if seqs:
                        old_t["spans"] = _merge_spans([*(old_t.get("spans") or []), *[[s, s] for s in seqs]])
                        for s in seqs:
                            turns_by_seq[s]["topic_id"] = old_t["topic_id"]
                            assigned_seqs.add(s)
                        self._refresh_topic_stats(old_t, turns_by_seq)
                continue

            if op == "PATCH_TOPIC":
                tgt = next((t for t in topics if t["topic_id"] == target_tid), None)
                if tgt:
                    self._apply_patch(tgt, seqs[-1] if seqs else end_seq, reason, anchors)
                    if seqs:
                        tgt["spans"] = _merge_spans([*(tgt.get("spans") or []), *[[s, s] for s in seqs]])
                        for s in seqs:
                            turns_by_seq[s]["topic_id"] = tgt["topic_id"]
                            assigned_seqs.add(s)
                        self._refresh_topic_stats(tgt, turns_by_seq)
                continue

            if op in ("APPEND_OPEN", "REOPEN_MERGE"):
                tgt = next((t for t in topics if t["topic_id"] == (target_tid or tid)), None)
                if tgt is None and op == "APPEND_OPEN":
                    tgt = next((t for t in reversed(topics) if t.get("archive_status") == "OPEN"), None)
                if tgt and seqs:
                    for t in topics:
                        if t["topic_id"] != tgt["topic_id"] and t.get("archive_status") == "OPEN":
                            t["archive_status"] = "CLOSED"
                    tgt["spans"] = _merge_spans([*(tgt.get("spans") or []), *[[s, s] for s in seqs]])
                    if summary:
                        tgt["summary"] = summary
                    if anchors:
                        merged = list(anchors) + [a for a in (tgt.get("anchors") or []) if a not in anchors]
                        tgt["anchors"] = merged[:10]
                    tgt["archive_status"] = status_after
                    tgt["updated_ts"] = now
                    for s in seqs:
                        turns_by_seq[s]["topic_id"] = tgt["topic_id"]
                        assigned_seqs.add(s)
                    self._refresh_topic_stats(tgt, turns_by_seq)
                    continue

            if not seqs:
                continue

            for t in topics:
                if t.get("archive_status") == "OPEN":
                    t["archive_status"] = "CLOSED"
            parent_id = target_tid if op == "SPLIT_SUBTOPIC" and target_tid else None
            new_tid = self._alloc_topic_id(idx, parent_id=parent_id)
            new_t = {
                "topic_id": new_tid,
                "parent_topic_id": parent_id.split("_p")[0] if parent_id else None,
                "title": title or f"议题{new_tid}",
                "spans": _merge_spans([[s, s] for s in seqs]),
                "turn_count": len(seqs),
                "total_tokens": sum(int(turns_by_seq[s].get("token_count", 0)) for s in seqs),
                "summary": summary or f"讨论第#{seqs[0]}-#{seqs[-1]}轮内容",
                "anchors": anchors or _extract_anchors([turns_by_seq[s]["user_content"] for s in seqs], 8),
                "archive_status": status_after,
                "validity": "ACTIVE",
                "superseded_by": None,
                "patches": [],
                "last_hit_seq": seqs[-1],
                "centroid_vec": [],
                "vec_model": turns_by_seq[seqs[-1]].get("vec_model") or "hashing",
                "created_ts": now,
                "updated_ts": now,
            }
            topics.append(new_t)
            for s in seqs:
                turns_by_seq[s]["topic_id"] = new_tid
                assigned_seqs.add(s)
            self._refresh_topic_stats(new_t, turns_by_seq)
            if op == "SUPERSEDE_TOPIC" and target_tid:
                old_t = next((t for t in topics if t["topic_id"] == target_tid and t["topic_id"] != new_tid), None)
                if old_t:
                    self._apply_supersede(old_t, new_tid, seqs, reason)

        uncovered = [t for t in batch_turns if int(t["turn_seq"]) not in assigned_seqs]
        if uncovered:
            self._deterministic_segment_batch(idx, turns_by_seq, uncovered, cfg)

        for t_obj in batch_turns:
            t_obj["is_archived"] = True
        if topics:
            for t in topics[:-1]:
                if t.get("archive_status") == "OPEN" and _topic_max_seq(t) < end_seq:
                    t["archive_status"] = "CLOSED"
        if res.get("updated_rolling_state"):
            idx["rolling_state"] = str(res["updated_rolling_state"])[:250]
        return True

    def after_run(self, ctx: PluginContext, answer: str, config: dict) -> dict:
        cfg = {**self.default_config, **(config or {})}
        user_text = (ctx.user_input or "").strip()
        ans_text = (answer or "").strip()
        scope, sid = _split_session_key(ctx.session_key, ctx.agent_id)
        if not user_text and not ans_text:
            return {"saved": 0, "scope": scope, "session_id": sid}

        turn_blob = f"问：{user_text[:300]}\n答：{ans_text[:250]}"
        vecs, vec_model = _embed_texts_for_memory([turn_blob], cfg)
        vec = vecs[0] if vecs else []
        now = int(time.time())
        tool_digest = list(getattr(ctx, "tool_digest", None) or [])

        high_tokens = max(1000, int(cfg.get("high_watermark_tokens", 24000)))
        high_turns = max(2, int(cfg.get("high_watermark_turns", 28)))
        low_tokens = max(400, int(cfg.get("low_watermark_tokens", 8000)))
        min_hot = max(1, int(cfg.get("min_hot_turns", 8)))

        with _MEM_LOCK:
            idx, turns, idx_p, turns_p = self._load(ctx.session_key, ctx.agent_id)
            next_seq = max(int(idx.get("last_turn_seq") or 0), max((int(t.get("turn_seq", 0)) for t in turns), default=0)) + 1
            new_turn = {
                "turn_seq": next_seq,
                "user_content": user_text,
                "assistant_content": ans_text,
                "tool_digest": tool_digest,
                "token_count": _estimate_tokens(user_text) + _estimate_tokens(ans_text),
                "topic_id": None,
                "is_archived": False,
                "vec": vec,
                "vec_model": vec_model,
                "ts": now,
            }
            turns.append(new_turn)
            idx["last_turn_seq"] = next_seq

            run_cfg = {**cfg, "_active_model": str(getattr(ctx, "active_model", "") or "")}
            hook_info = None
            if bool(cfg.get("negation_fast_hook", True)):
                hook_info = self._run_negation_fast_hook(idx, new_turn, run_cfg)

            watermark = int(idx.get("archived_watermark_seq") or 0)
            unarchived = sorted(
                (t for t in turns if not t.get("is_archived") and int(t.get("turn_seq", 0)) > watermark),
                key=lambda x: int(x["turn_seq"]),
            )
            unarchived_tokens = sum(int(t.get("token_count", 0)) for t in unarchived)
            compacted = 0

            if unarchived and (unarchived_tokens >= high_tokens or len(unarchived) >= high_turns):
                keep: list[dict] = []
                keep_tokens = 0
                for t in reversed(unarchived):
                    if len(keep) >= min_hot and (keep_tokens >= low_tokens or unarchived_tokens < high_tokens):
                        break
                    if (
                        len(keep) >= 1
                        and (keep_tokens + int(t.get("token_count", 0))) > int(high_tokens * 0.75)
                        and (len(unarchived) - len(keep)) >= 1
                    ):
                        break
                    keep.append(t)
                    keep_tokens += int(t.get("token_count", 0))
                if len(keep) >= len(unarchived) and len(unarchived) > 1:
                    keep = keep[:len(unarchived) - 1]
                archive_count = len(unarchived) - len(keep)
                if archive_count > 0:
                    batch_turns = unarchived[:archive_count]
                    turns_by_seq = {int(t["turn_seq"]): t for t in turns}
                    used_llm = self._llm_segment_batch(idx, turns_by_seq, batch_turns, run_cfg)
                    if not used_llm:
                        self._deterministic_segment_batch(idx, turns_by_seq, batch_turns, cfg)
                    self._backfill_pending_supersede(idx)
                    idx["archived_watermark_seq"] = int(batch_turns[-1]["turn_seq"])
                    idx["compaction_gen"] = int(idx.get("compaction_gen") or 0) + 1
                    compacted = len(batch_turns)

            _atomic_write_json(turns_p, turns)
            _atomic_write_json(idx_p, idx)

        return {
            "saved": 1,
            "turn_seq": next_seq,
            "total_turns": len(turns),
            "compacted": compacted,
            "topics_count": len(idx.get("topics") or []),
            "archived_watermark_seq": int(idx.get("archived_watermark_seq") or 0),
            "negation_hook": hook_info,
            "scope": scope,
            "session_id": sid,
        }

    @staticmethod
    def _wrap_defense_banner(
        body_text: str,
        hit_topics: list[dict],
        included_seqs: set[int],
        turns_by_seq: dict[int, dict],
    ) -> str:
        """第四道防线：出库动态红牌警告封条 + PARTIAL_PATCHED 读旧强绑新补丁。"""
        warnings: list[str] = []
        patch_blocks: list[str] = []
        seen_patch_seqs: set[int] = set()

        for t in hit_topics:
            val = t.get("validity", "ACTIVE")
            tid = t.get("topic_id", "")
            if val == "SUPERSEDED":
                sb = t.get("superseded_by") or {}
                by_ref = _format_superseded_ref(sb)
                reason = str(sb.get("reason") or "已在后续对话中被否定作废")
                spans_txt = _format_spans(t.get("spans") or [])
                warnings.append(
                    "====================================================================\n"
                    f"🚨【严重时序警告：已废弃方案 (SUPERSEDED)】\n"
                    f"以下归属 {tid}（轮次 #{spans_txt}）的方案已在后续 {by_ref} 被明确否定作废！\n"
                    f"▶ 废弃原因/替代说明：{reason}\n"
                    "▶ 警告：除非用户明确要求回顾历史旧方案，否则严禁采纳下方原文中的已作废设计！\n"
                    "===================================================================="
                )
            elif val == "PARTIAL_PATCHED":
                patches = t.get("patches") or []
                all_p_turns = sorted({int(p["turn"]) for p in patches if p.get("turn")})
                missing_p = [ps for ps in all_p_turns if ps not in included_seqs and ps not in seen_patch_seqs]
                if missing_p:
                    lines = []
                    for ps in missing_p:
                        seen_patch_seqs.add(ps)
                        pt = turns_by_seq.get(ps)
                        if pt:
                            lines.append(f"#{ps} 用户：{pt.get('user_content', '')}\n#{ps} 助手：{pt.get('assistant_content', '')}")
                    if lines:
                        p_str = ", ".join(f"#{s}" for s in missing_p)
                        patch_blocks.append(
                            "====================================================================\n"
                            f"🔄【自动附带后续局部修订补丁（以此最新修改为准！）】\n"
                            f"检测到主题 {tid} 在第 {p_str} 轮发生过局部变更，已自动为您追加最新修订原文：\n"
                            + "\n---\n".join(lines)
                            + "\n===================================================================="
                        )
                elif all_p_turns:
                    p_str = ", ".join(f"#{s}" for s in all_p_turns)
                    warnings.append(
                        f"🔄【局部修订提示】主题 {tid} 在第 {p_str} 轮发生过局部修订（已在下方对应轮次原文中体现，请以最新修订轮参数为准）。"
                    )

        parts = []
        if warnings:
            parts.append("\n".join(warnings))
        parts.append(body_text)
        if patch_blocks:
            parts.append("\n".join(patch_blocks))
        return "\n\n".join(p for p in parts if p)

    @staticmethod
    def _format_turn_record(t: dict, topic_id: str = "") -> str:
        seq = int(t.get("turn_seq", 0))
        tag = f" (归属 {topic_id})" if topic_id else ""
        lines = [f"[第 #{seq} 轮{tag}]", f"用户：{t.get('user_content', '')}", f"助手：{t.get('assistant_content', '')}"]
        td = t.get("tool_digest") or []
        if td:
            brief = ", ".join(f"{x.get('tool', '')}" for x in td[:4] if isinstance(x, dict))
            if brief:
                lines.append(f"工具记录：{brief}")
        return "\n".join(lines)

    def execute_tool(self, tool_name: str, args: dict, *, session_key: str, config: dict | None = None) -> str:
        if tool_name != "recall_short_term_memory":
            return f"未知工具: {tool_name}"
        cfg = {**self.default_config, **(config or {})}
        args = args if isinstance(args, dict) else {}
        topic_id = str(args.get("topic_id") or "").strip()
        turn_range = str(args.get("turn_range") or "").strip()
        query = str(args.get("query") or "").strip()
        max_tokens = min(8000, max(400, int(args.get("max_tokens") or cfg.get("recall_default_max_tokens", 4000))))

        with _MEM_LOCK:
            idx, turns, idx_p, _turns_p = self._load(session_key)
            if not turns:
                return "当前会话短期记忆库为空，暂无历史对话记录。"

            turns_by_seq = {int(t["turn_seq"]): t for t in turns}
            topics = idx.get("topics") or []
            topics_by_id = {t["topic_id"]: t for t in topics}

            def _owner_topic(seq: int) -> dict | None:
                for t in topics:
                    if _topic_contains_seq(t, seq):
                        return t
                t_tid = turns_by_seq.get(seq, {}).get("topic_id")
                return topics_by_id.get(t_tid) if t_tid else None

            m_off = re.match(r"^#?(\d+):offset=(\d+)$", turn_range)
            if m_off:
                seq = int(m_off.group(1))
                offset = int(m_off.group(2))
                t_obj = turns_by_seq.get(seq)
                if not t_obj:
                    return f"未找到第 #{seq} 轮原始对话。"
                full = self._format_turn_record(t_obj, (_owner_topic(seq) or {}).get("topic_id", ""))
                char_budget = max(800, int(max_tokens * 1.4))
                chunk = full[offset:offset + char_budget]
                next_off = offset + len(chunk)
                note = (
                    f"\n\n[分片阅读：当前字符 {offset}~{next_off}/{len(full)}，继续阅读请传 turn_range=\"{seq}:offset={next_off}\"]"
                    if next_off < len(full) else "\n\n[已读完本轮全部内容]"
                )
                owner = _owner_topic(seq)
                if owner:
                    owner["last_hit_seq"] = max(int(owner.get("last_hit_seq") or 0), int(idx.get("last_turn_seq") or seq))
                    _atomic_write_json(idx_p, idx)
                return self._wrap_defense_banner(chunk + note, [owner] if owner else [], {seq}, turns_by_seq)

            if topic_id or turn_range:
                cand_seqs: list[int] = []
                hit_topics: list[dict] = []
                if topic_id:
                    t_match = topics_by_id.get(topic_id) or next(
                        (t for k, t in topics_by_id.items() if k.lower() == topic_id.lower()),
                        None,
                    )
                    if not t_match:
                        avail = ", ".join(t["topic_id"] for t in topics[:20]) or "无"
                        return f"未找到主题编号「{topic_id}」。当前可用主题：{avail}"
                    hit_topics.append(t_match)
                    cand_seqs = [s for s in _topic_seqs(t_match) if s in turns_by_seq]
                    t_match["last_hit_seq"] = max(int(t_match.get("last_hit_seq") or 0), int(idx.get("last_turn_seq") or 0))
                else:
                    cand_seqs = sorted(turns_by_seq.keys())

                if turn_range:
                    m_rng = re.match(r"^#?(\d+)(?:\s*[-~到]\s*#?(\d+))?$", turn_range)
                    if not m_rng:
                        return f"turn_range 格式无效: {turn_range}，示例：'9-14' 或 '12'"
                    r_a = int(m_rng.group(1))
                    r_b = int(m_rng.group(2) or r_a)
                    lo, hi = min(r_a, r_b), max(r_a, r_b)
                    cand_seqs = [s for s in cand_seqs if lo <= s <= hi]

                if not cand_seqs:
                    return "指定主题或轮次区间内无原始对话记录。"

                total_cand_tk = sum(int(turns_by_seq[s].get("token_count", 0)) for s in cand_seqs)
                if query and total_cand_tk > max_tokens:
                    q_terms = _extract_terms(query)
                    best_pos = max(
                        range(len(cand_seqs)),
                        key=lambda i: len(q_terms & _extract_terms(
                            turns_by_seq[cand_seqs[i]].get("user_content", "") + " " + turns_by_seq[cand_seqs[i]].get("assistant_content", "")
                        )),
                    )
                    cand_seqs = cand_seqs[max(0, best_pos - 1):]

                picked_blocks: list[str] = []
                included_seqs: set[int] = set()
                used_tk = 0
                last_idx = -1
                for pos, s in enumerate(cand_seqs):
                    t_obj = turns_by_seq[s]
                    owner = _owner_topic(s)
                    if owner and owner not in hit_topics:
                        hit_topics.append(owner)
                    blk = self._format_turn_record(t_obj, owner["topic_id"] if owner else "")
                    blk_tk = _estimate_tokens(blk)
                    if picked_blocks and used_tk + blk_tk > max_tokens:
                        break
                    if not picked_blocks and blk_tk > max_tokens:
                        blk = _fold_long_message(blk, s, max_tokens // 2)
                        blk_tk = _estimate_tokens(blk)
                    picked_blocks.append(blk)
                    included_seqs.add(s)
                    used_tk += blk_tk
                    last_idx = pos

                if hit_topics:
                    _atomic_write_json(idx_p, idx)

                body = "\n\n---\n\n".join(picked_blocks)
                if 0 <= last_idx < len(cand_seqs) - 1:
                    rem_start = cand_seqs[last_idx + 1]
                    rem_end = cand_seqs[-1]
                    body += (
                        f"\n\n[分页提示：本次已返回 #{cand_seqs[0]}~#{cand_seqs[last_idx]}（约 {used_tk} tokens），"
                        f"剩余轮次请传 turn_range=\"{rem_start}-{rem_end}\" 继续调取]"
                    )
                return self._wrap_defense_banner(body, hit_topics, included_seqs, turns_by_seq)

            if not query:
                return "请至少提供 topic_id、turn_range 或 query 之一。"

            pool = [t for t in turns if t.get("is_archived")] or turns
            q_vecs, q_model = _embed_texts_for_memory([query], cfg)
            q_vec = q_vecs[0] if q_vecs else []
            q_terms = _extract_terms(query)
            is_retro = bool(_RETROSPECTIVE_QUERY_RE.search(query))
            sup_weight = 1.0 if is_retro else float(cfg.get("superseded_weight", 0.20))

            lex_list: list[tuple[float, dict]] = []
            vec_list: list[tuple[float, dict]] = []
            for t_obj in pool:
                blob = f"{t_obj.get('user_content', '')}\n{t_obj.get('assistant_content', '')}"
                t_terms = _extract_terms(blob)
                ov = len(q_terms & t_terms)
                lex_s = ov / max(1, min(len(q_terms), 5)) if q_terms else 0.0
                t_vec = t_obj.get("vec") or []
                if len(t_vec) != len(q_vec) or (t_obj.get("vec_model") != q_model and q_model != "hashing"):
                    t_vec = _hash_embed_texts([blob[:550]], len(q_vec))[0] if q_vec else []
                vec_s = max(0.0, _cosine(q_vec, t_vec)) if (q_vec and t_vec and len(q_vec) == len(t_vec)) else 0.0
                lex_list.append((lex_s, t_obj))
                vec_list.append((vec_s, t_obj))

            lex_rank = {int(t["turn_seq"]): r for r, (_, t) in enumerate(sorted(lex_list, key=lambda x: -x[0]), 1)}
            vec_rank = {int(t["turn_seq"]): r for r, (_, t) in enumerate(sorted(vec_list, key=lambda x: -x[0]), 1)}
            lex_map = {int(t["turn_seq"]): s for s, t in lex_list}
            vec_map = {int(t["turn_seq"]): s for s, t in vec_list}

            scored_hits: list[dict] = []
            for t_obj in pool:
                seq = int(t_obj["turn_seq"])
                rrf = (1.0 / (60 + lex_rank[seq])) + (1.0 / (60 + vec_rank[seq]))
                raw_score = 0.45 * lex_map[seq] + 0.40 * vec_map[seq] + 6.0 * rrf
                owner = _owner_topic(seq)
                val = owner.get("validity", "ACTIVE") if owner else "ACTIVE"
                w = sup_weight if val == "SUPERSEDED" else (0.9 if val == "PARTIAL_PATCHED" else 1.0)
                scored_hits.append({"seq": seq, "turn": t_obj, "owner": owner, "score": raw_score * w, "weight": w})

            scored_hits.sort(key=lambda x: x["score"], reverse=True)
            if len(scored_hits) > 1:
                top_slice = scored_hits[:8]
                rr = _rerank_for_memory(
                    query,
                    [f"{h['turn'].get('user_content', '')[:250]}\n{h['turn'].get('assistant_content', '')[:250]}" for h in top_slice],
                    cfg,
                )
                if rr:
                    for i, h in enumerate(top_slice):
                        if i in rr:
                            h["score"] = (0.4 * float(rr[i]) + 0.6 * (h["score"] / max(h["weight"], 1e-6))) * h["weight"]
                    scored_hits.sort(key=lambda x: x["score"], reverse=True)

            top_seqs = [h["seq"] for h in scored_hits[:3]]
            expanded_seqs: list[int] = []
            seen_s: set[int] = set()
            for center in top_seqs:
                for nb in (center - 1, center, center + 1):
                    if nb in turns_by_seq and nb not in seen_s:
                        seen_s.add(nb)
                        expanded_seqs.append(nb)
            expanded_seqs.sort()

            picked_blocks = []
            included_seqs = set()
            hit_topics = []
            used_tk = 0
            for s in expanded_seqs:
                t_obj = turns_by_seq[s]
                owner = _owner_topic(s)
                if owner and owner not in hit_topics:
                    hit_topics.append(owner)
                    owner["last_hit_seq"] = max(int(owner.get("last_hit_seq") or 0), int(idx.get("last_turn_seq") or 0))
                blk = self._format_turn_record(t_obj, owner["topic_id"] if owner else "")
                blk_tk = _estimate_tokens(blk)
                if picked_blocks and used_tk + blk_tk > max_tokens:
                    break
                if not picked_blocks and blk_tk > max_tokens:
                    blk = _fold_long_message(blk, s, max_tokens // 2)
                    blk_tk = _estimate_tokens(blk)
                picked_blocks.append(blk)
                included_seqs.add(s)
                used_tk += blk_tk

            if hit_topics:
                _atomic_write_json(idx_p, idx)

            body = "【会话内混合检索命中（含 ±1 邻域上下文）】\n\n" + "\n\n---\n\n".join(picked_blocks)
            return self._wrap_defense_banner(body, hit_topics, included_seqs, turns_by_seq)


# ── 2. ChunkingStrategy（真实驱动 RAG 分块与长文本切片）──

class ChunkingPlugin:
    key = "chunking_fixed"
    extension_point = "ChunkingStrategy"
    slot_semantics = "single"
    config_schema = {
        "chunk_size": {"type": "int", "default": 400},
        "overlap": {"type": "int", "default": 50},
    }

    def apply(self, ctx: PluginContext, config: dict) -> dict:
        chunk_size = max(100, int(config.get("chunk_size", 400)))
        overlap = max(0, min(int(config.get("overlap", 50)), chunk_size // 2))
        return {"chunk_size": chunk_size, "overlap": overlap}

    @staticmethod
    def chunk(text: str, config: dict) -> list[str]:
        chunk_size = max(100, int(config.get("chunk_size", 400)))
        overlap = max(0, min(int(config.get("overlap", 50)), chunk_size // 2))
        if not text:
            return []
        if len(text) <= chunk_size:
            return [text]
        step = max(chunk_size - overlap, 1)
        out: list[str] = []
        i = 0
        n = len(text)
        while i < n:
            end = min(i + chunk_size, n)
            # 尽量在句末/换行处切分，避免截断句子
            if end < n:
                window = text[i + chunk_size // 2:end]
                cut = max(window.rfind("\n"), window.rfind("。"), window.rfind("."), window.rfind("；"))
                if cut > 0:
                    end = i + chunk_size // 2 + cut + 1
            seg = text[i:end].strip()
            if seg:
                out.append(seg)
            if end >= n:
                break
            i = max(end - overlap, i + 1)
        return out


# ── 3. IntentRecognizer（真实路由与策略引导）──

class IntentPlugin:
    key = "intent_keyword"
    extension_point = "IntentRecognizer"
    slot_semantics = "single"
    config_schema = {
        "rules": {"type": "object", "default": {}},
        "skip_rag_on_chitchat": {"type": "bool", "default": True},
    }

    DEFAULT_RULES = {
        "chitchat": ["你好", "您好", "嗨", "hello", "hi", "谢谢", "感谢", "再见", "拜拜", "早上好", "晚上好"],
        "search_knowledge": ["查", "找", "检索", "搜索", "文档", "制度", "政策", "规定", "合同", "条款", "什么是", "为什么", "怎么"],
        "summarize": ["总结", "汇总", "归纳", "提炼", "摘要", "概览", "要点"],
        "task_execute": ["生成", "制作", "导出", "运行", "执行", "计算", "分析", "写一份", "报表", "日报", "周报", "月报"],
    }

    INTENT_GUIDANCE = {
        "chitchat": "当前为日常寒暄/闲聊意图，请自然简洁友好地回应即可，无需强行引用知识库。",
        "search_knowledge": "当前为知识检索问答意图，请优先依据知识库检索到的真实片段作答，并注明信息来源。",
        "summarize": "当前为总结提炼意图，请按条理清晰、分点归纳的方式输出核心要点。",
        "task_execute": "当前为任务执行意图，请结合已装配的 Skill 与工具按步骤完成交付。",
    }

    def apply(self, ctx: PluginContext, config: dict) -> dict:
        custom_rules = config.get("rules") if isinstance(config.get("rules"), dict) else {}
        rules = {**self.DEFAULT_RULES, **custom_rules}
        skip_rag_on_chitchat = bool(config.get("skip_rag_on_chitchat", True))

        text = (ctx.user_input or "").strip()
        text_lower = text.lower()
        best_intent, best_hits, best_matched = "general", 0, []

        for intent, keywords in rules.items():
            if not isinstance(keywords, list):
                continue
            matched = [kw for kw in keywords if kw and kw.lower() in text_lower]
            # 闲聊只在短句（<=16字）且未命中其他业务意图时优先
            if intent == "chitchat" and len(text) > 16:
                continue
            if len(matched) > best_hits:
                best_intent, best_hits, best_matched = intent, len(matched), matched

        confidence = min(0.55 + 0.15 * best_hits, 0.95) if best_hits > 0 else 0.35
        ctx.intent = {
            "intent": best_intent,
            "confidence": round(confidence, 2),
            "matched": best_matched[:5],
        }

        # 真正驱动后续生命周期行为
        action_taken = "default"
        if best_intent == "chitchat" and skip_rag_on_chitchat and confidence >= 0.65:
            ctx.skip_rag = True
            action_taken = "skip_rag"
        elif best_intent == "search_knowledge":
            ctx.rag_top_k = max(ctx.rag_top_k or 5, 8)
            action_taken = "boost_rag_top_k=8"

        guidance = self.INTENT_GUIDANCE.get(best_intent, "")
        if guidance:
            ctx.injected_system = (ctx.injected_system + "\n" + guidance).strip()

        return {**ctx.intent, "action": action_taken}


# ── 4. ContextCompressor（相关性句级抽取 + 总预算压缩）──

class ContextCompressorPlugin:
    key = "compress_truncate"
    extension_point = "ContextCompressor"
    slot_semantics = "pipeline"
    config_schema = {
        "max_chars": {"type": "int", "default": 600},
        "max_total_chars": {"type": "int", "default": 1800},
    }

    @staticmethod
    def _compress_text(text: str, query_terms: set[str], limit: int) -> str:
        if len(text) <= limit:
            return text
        # 按中英文句末拆句，优先保留与用户提问最相关的句子并维持原文顺序
        sents = [s.strip() for s in re.split(r"(?<=[。！？.!?\n])", text) if s.strip()]
        if len(sents) <= 1:
            return text[:limit].rstrip() + "…"

        scored = []
        for idx, s in enumerate(sents):
            hit = len(query_terms & _extract_terms(s)) if query_terms else 0
            # 首句通常含主题，给少量加权
            bonus = 0.5 if idx == 0 else 0.0
            scored.append((hit + bonus, idx, s))

        # 按相关度从高到低挑选直到塞满预算，再按原句顺序拼回
        scored.sort(key=lambda x: (-x[0], x[1]))
        chosen: list[tuple[int, str]] = []
        used = 0
        for _, idx, s in scored:
            if used + len(s) <= limit or not chosen:
                chosen.append((idx, s[:limit] if not chosen and len(s) > limit else s))
                used += len(chosen[-1][1])
            if used >= limit:
                break
        chosen.sort(key=lambda x: x[0])
        res = "".join(s for _, s in chosen)
        return res if len(res) >= len(text) else (res.rstrip("…") + "…")

    def apply(self, ctx: PluginContext, config: dict) -> dict:
        max_chars = max(120, int(config.get("max_chars", 600)))
        max_total = max(max_chars, int(config.get("max_total_chars", 1800)))
        chunks = ctx.retrieved_chunks or []
        before = sum(len(c.get("text", "")) for c in chunks)
        if not chunks:
            ctx.compressed = True
            return {"before_chars": 0, "after_chars": 0, "saved_pct": 0.0, "chunks_kept": 0}

        q_terms = _extract_terms(ctx.user_input)
        seen_sigs: set[str] = set()
        compressed: list[dict] = []
        total_used = 0

        for chunk in chunks:
            raw = (chunk.get("text") or "").strip()
            if not raw:
                continue
            sig = re.sub(r"\s+", "", raw[:80]).lower()
            if sig in seen_sigs:
                continue
            seen_sigs.add(sig)

            remaining = max_total - total_used
            if remaining < 80:
                break
            limit = min(max_chars, remaining)
            new_text = self._compress_text(raw, q_terms, limit)
            compressed.append({**chunk, "text": new_text})
            total_used += len(new_text)

        ctx.retrieved_chunks = compressed
        ctx.compressed = True
        after = sum(len(c.get("text", "")) for c in compressed)
        saved_pct = round((1 - after / before) * 100, 1) if before > 0 else 0.0
        return {
            "before_chars": before,
            "after_chars": after,
            "saved_pct": max(0.0, saved_pct),
            "chunks_kept": len(compressed),
            "chunks_dropped": len(chunks) - len(compressed),
        }


# ── 5. Zone D 动态防爆压缩（旁路暂存 + 分模态骨架压缩 + 游标精读）──

def _load_zone_d_guard():
    try:
        from ..services import zone_d_guard
        return zone_d_guard
    except ImportError:
        import importlib.util
        import sys

        mod_name = "_aws_zone_d_guard"
        if mod_name in sys.modules:
            return sys.modules[mod_name]
        guard_path = Path(__file__).resolve().parents[1] / "services" / "zone_d_guard.py"
        spec = importlib.util.spec_from_file_location(mod_name, str(guard_path))
        if not spec or not spec.loader:
            raise ImportError(f"无法加载 zone_d_guard: {guard_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod


class ZoneDCompressorPlugin:
    key = "compress_zone_d"
    display_name = "Zone D 动态防爆压缩"
    extension_point = "ContextCompressor"
    slot_semantics = "pipeline"
    default_config = {
        "zone_d_hard_cap_tokens": 16000,
        "zone_d_budget_ratio": 0.75,
        "zone_d_user_single_max_tokens": 4000,
        "zone_d_tool_single_max_tokens": 3000,
        "zone_d_react_stub_max_tokens": 250,
        "zone_d_read_default_tokens": 2000,
        "zone_d_read_hard_max_tokens": 3500,
        "zone_d_spill_disk_bytes": 2097152,
        "zone_d_safety_margin_tokens": 2000,
        "context_window_tokens": 0,
    }
    config_schema = {
        "zone_d_hard_cap_tokens": {"type": "int", "default": 16000},
        "zone_d_budget_ratio": {"type": "float", "default": 0.75},
        "zone_d_user_single_max_tokens": {"type": "int", "default": 4000},
        "zone_d_tool_single_max_tokens": {"type": "int", "default": 3000},
        "zone_d_react_stub_max_tokens": {"type": "int", "default": 250},
        "zone_d_read_default_tokens": {"type": "int", "default": 2000},
        "zone_d_read_hard_max_tokens": {"type": "int", "default": 3500},
        "zone_d_spill_disk_bytes": {"type": "int", "default": 2097152},
        "zone_d_safety_margin_tokens": {"type": "int", "default": 2000},
        "context_window_tokens": {"type": "int", "default": 0},
    }

    @staticmethod
    def get_tools() -> list[dict]:
        return [{
            "name": "read_zone_d_buffer",
            "description": (
                "从本轮超大用户输入、知识库片段或工具返回的内存暂存区中按坐标精确切片读取局部原文。"
                "严禁拉取全文，每次只定位最关心的行号区间、关键词或 JSON 过滤条件。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "buf_id": {"type": "string", "description": "暂存句柄编号（如 'D_USER_0'、'D_TOOL_1'）。"},
                    "line_range": {"type": "string", "description": "可选，按行号精确区间读取（如 '120-180'）。"},
                    "keyword": {"type": "string", "description": "可选，按关键词定位并自动返回命中位置前后 ±10 行的上下文原文。"},
                    "json_filter": {"type": "string", "description": "可选（仅 JSON 列表有效），条件或下标切片（如 'status=FAILED' 或 'items[20:30]'）。"},
                    "offset": {"type": "integer", "description": "可选，分页游标起始位置（默认 0）。"},
                    "max_tokens": {"type": "integer", "description": "单次返回切片最大 Token 上限（默认 2000，硬顶 3500）。"},
                },
                "required": ["buf_id"],
            },
        }]

    def apply(self, ctx: PluginContext, config: dict) -> dict:
        zg = _load_zone_d_guard()
        cfg = zg.normalize_config({**self.default_config, **(config or {})})
        raw_u = str(getattr(ctx, "raw_user_input", "") or ctx.user_input or "")
        ctx.raw_user_input = raw_u

        pad = zg.get_or_create_scratchpad(ctx.session_key, ctx.agent_id)
        tokens_b = _estimate_tokens(getattr(ctx, "injected_system", "") or "")
        c_src = getattr(ctx, "hot_history", None)
        if c_src is None:
            c_src = getattr(ctx, "history_input", None) or []
        tokens_c = sum(_estimate_tokens(str(m.get("content") or "")) for m in c_src)
        budget_info = zg.compute_zone_d_budget(
            2600, tokens_b, tokens_c, cfg, model=str(getattr(ctx, "active_model", "") or "")
        )
        budget_d = int(getattr(ctx, "zone_d_budget", 0) or budget_info["budget_d"])

        user_view, user_meta = zg.guard_zone_d_input(
            pad=pad,
            kind="user",
            source="user_input",
            raw_text=raw_u,
            query=raw_u[:600],
            available_budget=budget_d,
            cfg=cfg,
        )
        ctx.zone_d_user_view = user_view

        used_d = int(user_meta.get("compressed_tokens") or 0)
        rag_meta = {"compressed": False, "raw_tokens": 0, "compressed_tokens": 0, "saved_tokens": 0}
        chunks = getattr(ctx, "retrieved_chunks", None) or []
        if chunks:
            rag_raw = "知识库片段：\n" + "\n---\n".join(
                f"[{c.get('title', '')}] {c.get('text', '')}" for c in chunks[:8]
            )
            rem_b = max(600, budget_d - used_d)
            rag_view, rag_meta = zg.guard_zone_d_input(
                pad=pad,
                kind="rag",
                source="rag_search",
                raw_text=rag_raw,
                query=raw_u[:600],
                available_budget=rem_b,
                cfg=cfg,
            )
            if rag_meta.get("compressed"):
                ctx.zone_d_rag_view = rag_view
                ctx.compressed = True

        stats = {
            "plugin_active": True,
            "budget_d": budget_d,
            "user_guard": user_meta,
            "rag_guard": rag_meta,
            "spilled_buffers": pad.spilled_summaries(),
        }
        ctx.zone_d_stats = stats
        return {
            "zone_d_active": True,
            "budget_d": budget_d,
            "user_compressed": bool(user_meta.get("compressed")),
            "rag_compressed": bool(rag_meta.get("compressed")),
            "saved_tokens": int(user_meta.get("saved_tokens") or 0) + int(rag_meta.get("saved_tokens") or 0),
            "buffers_count": len(pad.entries),
        }

    def after_tool(
        self,
        ctx: PluginContext,
        tool_name: str,
        args: dict,
        observation: str,
        config: dict,
    ) -> dict:
        if tool_name == "read_zone_d_buffer":
            return {"observation": str(observation or ""), "skipped": True}
        zg = _load_zone_d_guard()
        cfg = zg.normalize_config({**self.default_config, **(config or {})})
        pad = zg.load_scratchpad_with_disk_fallback(ctx.session_key, ctx.agent_id)
        prev_stats = dict(getattr(ctx, "zone_d_stats", None) or {})
        budget_d = int(prev_stats.get("budget_d") or getattr(ctx, "zone_d_budget", 0) or cfg["zone_d_hard_cap_tokens"])
        used_user = int((prev_stats.get("user_guard") or {}).get("compressed_tokens") or 0)
        used_tools = sum(int(t.get("compressed_tokens") or 0) for t in (prev_stats.get("tool_guards") or []))
        rem_b = max(600, budget_d - used_user - min(used_tools, budget_d // 2))

        q_hint = str(getattr(ctx, "raw_user_input", "") or ctx.user_input or "")[:600]
        if isinstance(args, dict) and args.get("query"):
            q_hint = f"{args.get('query')} {q_hint}".strip()

        new_obs, t_meta = zg.guard_zone_d_input(
            pad=pad,
            kind="tool",
            source=tool_name or "tool",
            raw_text=str(observation or ""),
            query=q_hint,
            available_budget=rem_b,
            cfg=cfg,
        )
        t_list = list(prev_stats.get("tool_guards") or [])
        t_list.append(t_meta)
        prev_stats["tool_guards"] = t_list
        prev_stats["spilled_buffers"] = pad.spilled_summaries()
        ctx.zone_d_stats = prev_stats
        return {
            "observation": new_obs,
            "plugin_trace": {
                "tool": tool_name,
                "compressed": bool(t_meta.get("compressed")),
                "buf_id": t_meta.get("buf_id", ""),
                "modality": t_meta.get("modality", ""),
                "raw_tokens": t_meta.get("raw_tokens", 0),
                "compressed_tokens": t_meta.get("compressed_tokens", 0),
                "saved_tokens": t_meta.get("saved_tokens", 0),
                "saved_pct": t_meta.get("saved_pct", 0.0),
            },
        }

    def after_run(self, ctx: PluginContext, answer: str, config: dict) -> dict:
        zg = _load_zone_d_guard()
        cfg = zg.normalize_config({**self.default_config, **(config or {})})
        cleared = zg.clear_turn_scratch(
            ctx.session_key,
            ctx.agent_id,
            ttl_seconds=int(cfg.get("scratch_ttl_seconds") or 900),
        )
        return {"scratch_cleared": cleared}

    def execute_tool(self, tool_name: str, args: dict, *, session_key: str, config: dict | None = None) -> str:
        if tool_name != "read_zone_d_buffer":
            return f"未知工具: {tool_name}"
        zg = _load_zone_d_guard()
        cfg = {**self.default_config, **(config or {})}
        return zg.execute_read_zone_d_buffer(args, session_key=session_key, cfg=cfg)


# ── WorkflowNode（声明式工作流校验）──

class WorkflowRunner:
    """声明式工作流：{"steps": [{"plugin": "intent_keyword"}, {"step": "rag"}, {"step": "llm"}]}"""

    @staticmethod
    def validate(workflow: dict) -> list[str]:
        errors: list[str] = []
        steps = workflow.get("steps") if isinstance(workflow, dict) else None
        if steps is None:
            return errors
        if not isinstance(steps, list):
            return ["workflow.steps 必须是列表"]
        for i, step in enumerate(steps):
            if not isinstance(step, dict):
                errors.append(f"workflow.steps[{i}] 必须是对象")
            elif not (step.get("plugin") or step.get("step")):
                errors.append(f"workflow.steps[{i}] 缺少 plugin 或 step 字段")
        return errors


class LongTermMemoryPlugin:
    """跨会话长期记忆插件（Neo4j 5.x 本体图谱 + 挂载式经验卡）。"""

    key = "memory_long_term"
    display_name = "长期记忆（Neo4j本体图谱）"
    extension_point = "MemoryProvider"
    slot_semantics = "pipeline"
    default_config = {
        "storage_mode": "platform_neo4j",
        "user_scope": "user:default",
        "business_scope": "business:default",
        "mounted_domain_packs": ["domain:construction_labor"],
        "directory_max_tokens": 600,
        "recall_max_tokens": 2000,
        "default_max_hops": 2,
        "bridge_max_hops": 3,
        "max_recalls_per_turn": 3,
        "auto_distill_on_stm_archive": True,
        "promote_verify_threshold": 3,
        "schema_evolve_min_sessions": 3,
        "schema_evolve_min_instances": 5,
        "schema_evolve_sim_block": 0.80,
        "schema_evolve_max_types": 20,
    }
    config_schema = {
        "storage_mode": {"type": "str", "default": "platform_neo4j"},
        "user_scope": {"type": "str", "default": "user:default"},
        "business_scope": {"type": "str", "default": "business:default"},
        "mounted_domain_packs": {"type": "list", "default": ["domain:construction_labor"]},
        "directory_max_tokens": {"type": "int", "default": 600},
        "recall_max_tokens": {"type": "int", "default": 2000},
        "default_max_hops": {"type": "int", "default": 2},
        "bridge_max_hops": {"type": "int", "default": 3},
        "max_recalls_per_turn": {"type": "int", "default": 3},
        "auto_distill_on_stm_archive": {"type": "bool", "default": True},
        "promote_verify_threshold": {"type": "int", "default": 3},
        "schema_evolve_min_sessions": {"type": "int", "default": 3},
        "schema_evolve_min_instances": {"type": "int", "default": 5},
        "schema_evolve_sim_block": {"type": "float", "default": 0.80},
        "schema_evolve_max_types": {"type": "int", "default": 20},
    }

    @staticmethod
    def get_tools() -> list[dict]:
        return [
            {
                "name": "recall_ontology_memory",
                "description": "从 Neo4j 长期记忆本体图谱（用户画像/行业领域/公司业务 + 挂载式经验卡）执行多跳关联检索。请先结合上下文消除指代，再选择目标实体与查询模板。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "entities": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "语义分析后选定的 1~4 个目标实体名或 ID（如 ['张总', '贵阳工地工资核查']）。",
                        },
                        "template": {
                            "type": "string",
                            "enum": ["entity_neighborhood", "bridge_entities", "domain_hierarchy", "experience_search"],
                            "description": "查询模板：单/多实体周边与经验(1-2跳) | 双实体隐藏桥梁(<=3跳) | 行业规则垂直溯源(<=4跳) | 纯情境经验检索。",
                        },
                        "intent_query": {
                            "type": "string",
                            "description": "可选，当前面临的困境或问题描述，用于 Neo4j 原生向量兜底与匹配经验卡的 When 触发条件。",
                        },
                        "max_hops": {"type": "integer", "description": "单次物理跳数上限（常规 1~2，桥接最多 3，继承溯源最多 4）。"},
                        "include_superseded": {"type": "boolean", "description": "是否包含已废弃旧决策（默认 false）。"},
                    },
                },
            },
            {
                "name": "remember_memory",
                "description": "当用户表达长期偏好、红线规则、人物/生活信息、业务决策、避坑经验或实体间新关系时主动调用，写入 Neo4j 长期记忆图谱并自主选择关系连线（白名单外新关系会自动进入自进化蓄水池）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": ["entity", "experience", "relation"], "description": "写入实体(entity)、经验卡(experience)或仅给已有实体连线(relation)。"},
                        "layer": {"type": "string", "enum": ["person", "business", "domain"], "description": "所属本体层。"},
                        "entity_type": {
                            "type": "string",
                            "description": "实体类型。person层支持: Self/Person/OrgGroup/Health(健康医疗过敏)/Sports(体育运动)/Education(教育学习)/Family(家庭亲属)/Diet(饮食口味)/Hobby(兴趣娱乐旅行)/Finance(个人财务)/Lifestyle(生活习惯)/PersonTrait；business层支持: Project/BusinessRule/BusinessLine/BusinessSystem/Decision/Episode/Commitment；domain层支持: DomainConcept/DomainRule/DomainStage。",
                        },
                        "name": {"type": "string", "description": "实体标准名、经验卡标题或 relation 模式的起点实体名。"},
                        "content": {"type": "string", "description": "宽载荷自然语言描述或经验卡做法(Do)。"},
                        "trigger_when": {"type": "string", "description": "经验卡触发情境(When)。"},
                        "reason_why": {"type": "string", "description": "经验卡底层原因(Why)。"},
                        "anchor_entities": {"type": "array", "items": {"type": "string"}, "description": "经验卡挂载的本体实体名列表。"},
                        "relations": {
                            "type": "array",
                            "description": "可选，将当前实体连到已有实体的关系列表。常用白名单关系：FAMILY_OF/ALLERGIC_TO/LIKES/DISLIKES/PRACTICES/STUDIED_AT/LIVES_IN/REPORTS_TO/COLLABORATES_WITH/BELONGS_TO/OWNS/STAKEHOLDER_OF/EXPERT_IN/PART_OF/CONSTRAINED_BY/USES_SYSTEM/EXTENDS/IN_DOMAIN/FOLLOWS_UP；若白名单无合适关系可自定义大写英文或中文关系名触发关系自进化。",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "target": {"type": "string", "description": "目标已有实体名或别名"},
                                    "rel_type": {"type": "string", "description": "关系类型名"},
                                    "direction": {"type": "string", "enum": ["out", "in"], "description": "out=(当前节点)->(target)，in=(target)->(当前节点)，默认out"},
                                    "reason": {"type": "string", "description": "关系说明"},
                                },
                                "required": ["target", "rel_type"],
                            },
                        },
                        "rigidity": {"type": "string", "enum": ["HARD", "SOFT"], "description": "HARD 表示常驻硬准则，SOFT 表示常规记忆。"},
                        "subject_id": {"type": "string", "description": "可选，归属的人物主体 ID 或姓名（如 '刘瑞'、'安俊鹏'；不填则默认归属用户本人 Self，创建 Person 时自动以该人物为独立三层主体）。"},
                    },
                    "required": ["name"],
                },
            },
            {
                "name": "forget_memory",
                "description": "当用户明确要求遗忘、作废某条长期记忆或旧规则时调用，软归档该节点并记录审计日志。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name_or_id": {"type": "string", "description": "要遗忘的实体名或 node_id。"},
                        "reason": {"type": "string", "description": "遗忘或作废原因。"},
                    },
                    "required": ["name_or_id"],
                },
            },
        ]

    def apply(self, ctx: PluginContext, config: dict) -> dict:
        from ..services import ltm_service

        cfg = {**self.default_config, **(config or {})}
        try:
            prompt = ltm_service.build_zone_b_prompt(
                user_scope=str(cfg.get("user_scope") or "user:default"),
                business_scope=str(cfg.get("business_scope") or "business:default"),
                domain_packs=cfg.get("mounted_domain_packs") or None,
                max_chars=int(cfg.get("directory_max_tokens") or 600) * 3,
            )
            if prompt:
                ctx.injected_system = (
                    (ctx.injected_system + "\n\n" + prompt).strip() if ctx.injected_system else prompt
                )
            return {"injected": bool(prompt), "chars": len(prompt)}
        except Exception as exc:
            return {"injected": False, "error": str(exc)}

    def record(self, ctx: PluginContext, config: dict) -> dict:
        """对话后轻钩子：检测显式“记住/以后都”信号词，不阻塞主对话。"""
        user_q = str(ctx.query or "").strip()
        if not user_q:
            return {"recorded": False}
        if re.search(r"(?:记住|以后都|以后必须|切记|千万别忘了)", user_q):
            return {"recorded": True, "hint": "explicit_remember_signal_detected"}
        return {"recorded": False}

    def execute_tool(self, tool_name: str, args: dict, session_key: str = "", config: dict | None = None) -> str:
        from ..services import ltm_service

        cfg = {**self.default_config, **(config or {})}
        if tool_name == "recall_ontology_memory":
            res = ltm_service.recall_ontology_memory(
                entities=args.get("entities") or [],
                template=str(args.get("template") or "entity_neighborhood"),
                intent_query=str(args.get("intent_query") or ""),
                max_hops=int(args.get("max_hops") or cfg.get("default_max_hops") or 2),
                include_superseded=bool(args.get("include_superseded", False)),
                user_scope=str(cfg.get("user_scope") or "user:default"),
                business_scope=str(cfg.get("business_scope") or "business:default"),
                domain_packs=cfg.get("mounted_domain_packs") or None,
            )
            return str(res.get("brief") or "（未检索到相关长期记忆）")
        if tool_name == "remember_memory":
            res = ltm_service.remember_memory(
                kind=str(args.get("kind") or "entity"),
                layer=str(args.get("layer") or "business"),
                entity_type=str(args.get("entity_type") or "BusinessRule"),
                name=str(args.get("name") or ""),
                content=str(args.get("content") or ""),
                aliases=args.get("aliases") or [],
                rigidity=str(args.get("rigidity") or "HARD"),
                trigger_when=str(args.get("trigger_when") or ""),
                reason_why=str(args.get("reason_why") or ""),
                anchor_entities=args.get("anchor_entities") or [],
                relations=args.get("relations") or [],
                subject_id=str(args.get("subject_id") or ""),
                session_id=session_key,
            )
            return json.dumps(res, ensure_ascii=False)
        if tool_name == "forget_memory":
            res = ltm_service.forget_memory(
                name_or_id=str(args.get("name_or_id") or ""),
                reason=str(args.get("reason") or "用户要求遗忘"),
            )
            return json.dumps(res, ensure_ascii=False)
        return f"未知长期记忆工具: {tool_name}"


PLUGIN_REGISTRY = {
    "memory_short_term": ShortTermMemoryPlugin(),
    "memory_long_term": LongTermMemoryPlugin(),
    "intent_keyword": IntentPlugin(),
    "compress_truncate": ContextCompressorPlugin(),
    "compress_zone_d": ZoneDCompressorPlugin(),
}
