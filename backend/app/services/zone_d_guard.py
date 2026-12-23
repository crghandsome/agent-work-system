"""Zone D 动态防爆压缩、旁路暂存、游标精读、ReAct 步间衰减与四区上下文计量引擎。

对应设计文档：docs/zone-d-compression-design.md
特性：
1. 纯确定性毫秒级实现（< 5ms，零远程 LLM 调用，无额外首字延迟）。
2. 未超限 100% 原样直通；一旦超限则先将 100% 原文旁路暂存（内存 + 跨进程共享文件），
   再依嗅探模态（json / log / code / doc）压缩提炼结构骨架与位置路标写入 Zone D。
3. 提供 `read_zone_d_buffer` 游标切片精读（严格受 max_tokens <= 3500 截断）。
4. ReAct 步间“近清远淡”滑动衰减：历史已消化步骤观察原地降级为 <= 250 tk 存根。
5. 请求前终极熔断器 + 全量四区（Zone A/B/C/D）实时计量快照生成。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DEFAULT_ZONE_D_CONFIG: dict[str, Any] = {
    "zone_d_hard_cap_tokens": 16000,
    "zone_d_budget_ratio": 0.75,
    "zone_d_user_single_max_tokens": 4000,
    "zone_d_tool_single_max_tokens": 3000,
    "zone_d_react_stub_max_tokens": 250,
    "zone_d_read_default_tokens": 2000,
    "zone_d_read_hard_max_tokens": 3500,
    "zone_d_spill_disk_bytes": 2097152,
    "zone_d_safety_margin_tokens": 2000,
    "scratch_ttl_seconds": 900,
    "context_window_tokens": 0,
}

PLUGIN_KEY = "compress_zone_d"
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[mGKHF]")
_LOG_PREFIX_RE = re.compile(
    r"^\s*(?:\[?\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}|\d{2}:\d{2}:\d{2}|"
    r"\[?(?:INFO|WARN|WARNING|ERROR|ERR|DEBUG|TRACE|FATAL|CRITICAL)\]?[\s:\]])",
    re.I,
)
_LOG_ERROR_RE = re.compile(
    r"(?:Traceback \(most recent call last\)|Exception:|Error:|ERROR|FATAL|CRITICAL|"
    r"Caused by:|Panic:|panic:|failed|FAILED|timeout|TIMED OUT|refused|denied|失败|超时|异常|报错)",
    re.I,
)
_LOG_NORM_TS_RE = re.compile(r"\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?Z?")
_LOG_NORM_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
_LOG_NORM_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_LOG_NORM_NUM_RE = re.compile(r"\b\d+\b")

_CODE_FENCE_RE = re.compile(r"```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```", re.M)
_CODE_SIG_RE = re.compile(
    r"^\s*(?:(?:async\s+)?def\s+([A-Za-z_]\w*)|class\s+([A-Za-z_]\w*)|"
    r"(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)|"
    r"(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>|"
    r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TABLE|VIEW|FUNCTION|PROCEDURE)\s+(?:IF\s+NOT\s+EXISTS\s+)?([`\"\w.]+))",
    re.I,
)
_CODE_IMPORT_RE = re.compile(r"^\s*(?:import\s+|from\s+\S+\s+import\s+|package\s+|#include\s+|using\s+|const\s+\w+\s*=\s*require\()")
_DOC_HEADING_RE = re.compile(
    r"^\s*(#{1,4}\s+.+|[一二三四五六七八九十]+、\s*.+|（[一二三四五六七八九十]+）\s*.+|"
    r"第[一二三四五六七八九十0-9]+[章节条款]\s*.*|\d+(?:\.\d+){0,2}\s+\S.*)$"
)
_INSTRUCTION_HINT_RE = re.compile(
    r"(?:请|帮我|帮忙|请问|怎么|为什么|如何|是否|能否|列出|总结|分析|提取|找出|排查|对比|计算|统计|解释|生成|改写|？|\?)"
)

_MODALITY_LABELS = {
    "json": "JSON/结构化表格",
    "log": "运行日志/报错栈",
    "code": "源码/SQL/配置",
    "doc": "长文档/自然语言",
}

_SCRATCH_LOCK = threading.RLock()
_SCRATCH_CACHE: dict[str, "ZoneDScratchpad"] = {}
_ACTIVE_PAD_TL = threading.local()


# ── 基础工具函数（与 builtin.py & cordis_kernel.js 字节对齐）──

def estimate_tokens(text: str) -> int:
    s = str(text or "")
    if not s:
        return 0
    cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    non_cjk = len(s) - cjk
    return max(1, int(round(cjk * 1.2 + non_cjk * 0.35)))


def extract_terms(text: str) -> set[str]:
    s = (text or "").lower()
    en = set(re.findall(r"[a-z0-9_]{2,}", s))
    zh = {
        s[i:i + 2]
        for i in range(len(s) - 1)
        if "\u4e00" <= s[i] <= "\u9fff" and "\u4e00" <= s[i + 1] <= "\u9fff"
    }
    return en | zh


def _safe_segment(raw: str, fallback: str = "default") -> str:
    s = re.sub(r"[^a-zA-Z0-9._\-\u4e00-\u9fff]", "_", str(raw or ""))[:80]
    return s if s and s not in (".", "..") else fallback


def _fnv1a_32(text: str) -> int:
    h = 2166136261
    for b in text.encode("utf-8"):
        h ^= b
        h = (h * 16777619) & 0xFFFFFFFF
    return h


def split_session_key(session_key: str, agent_id: str = "") -> tuple[str, str]:
    raw = str(session_key or "").strip()
    if ":" in raw:
        scope, sid = raw.split(":", 1)
    else:
        scope, sid = raw, "default"
    scope = scope.strip() or str(agent_id or "default").strip() or "default"
    sid = sid.strip() or "default"
    return scope, sid


def session_slug(session_id: str) -> str:
    s = _safe_segment(session_id, "default")
    if len(s) > 60:
        s = f"{s[:51]}_{_fnv1a_32(session_id):08x}"
    return s


def _plugin_storage_root() -> Path:
    raw = os.environ.get("AWS_PLUGIN_STORAGE_DIR", "").strip()
    root = Path(raw) if raw else (Path(os.environ.get("AWS_ARTIFACTS_DIR", "/srv/data/artifacts")) / "plugin-storage")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _scratch_dir(scope: str, plugin_key: str = PLUGIN_KEY) -> Path:
    d = _plugin_storage_root() / _safe_segment(scope, "default") / _safe_segment(plugin_key, PLUGIN_KEY)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _scratch_file(session_key: str, agent_id: str = "", plugin_key: str = PLUGIN_KEY) -> Path:
    scope, sid = split_session_key(session_key, agent_id)
    slug = session_slug(sid)
    return _scratch_dir(scope, plugin_key) / f"scratch_{slug}.json"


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


def normalize_config(cfg: dict | None = None) -> dict[str, Any]:
    out = dict(DEFAULT_ZONE_D_CONFIG)
    if not isinstance(cfg, dict):
        return out
    aliases = {
        "hard_cap_tokens": "zone_d_hard_cap_tokens",
        "budget_ratio": "zone_d_budget_ratio",
        "user_single_max_tokens": "zone_d_user_single_max_tokens",
        "tool_single_max_tokens": "zone_d_tool_single_max_tokens",
        "react_stub_max_tokens": "zone_d_react_stub_max_tokens",
        "read_default_tokens": "zone_d_read_default_tokens",
        "read_hard_max_tokens": "zone_d_read_hard_max_tokens",
        "spill_disk_bytes": "zone_d_spill_disk_bytes",
        "safety_margin_tokens": "zone_d_safety_margin_tokens",
    }
    for k, v in cfg.items():
        if v is None:
            continue
        target = aliases.get(k, k)
        out[target] = v
    return out


# ── 模型窗口解析与动态预算门控 ──

def resolve_context_window(model: str = "", cfg: dict | None = None) -> tuple[int, int]:
    """返回 (context_window, max_output_reserve)。"""
    ncfg = normalize_config(cfg)
    override = int(ncfg.get("context_window_tokens") or 0)
    if override > 0:
        return override, min(16384, max(1024, override // 4))
    low = (model or "").strip().lower()
    if low.startswith("minimax"):
        return 200000, 16384
    if low.startswith("qwen"):
        return 131072, 16384
    if low.startswith("claude"):
        return 200000, 16384
    return 128000, 16384


def compute_zone_d_budget(
    tokens_a: int,
    tokens_b: int,
    tokens_c: int,
    cfg: dict | None = None,
    model: str = "",
) -> dict[str, int | float]:
    ncfg = normalize_config(cfg)
    win, out_res = resolve_context_window(model, ncfg)
    hard_cap = max(1200, int(ncfg.get("zone_d_hard_cap_tokens") or 16000))
    ratio = min(0.95, max(0.25, float(ncfg.get("zone_d_budget_ratio") or 0.75)))
    safety = max(500, int(ncfg.get("zone_d_safety_margin_tokens") or 2000))
    abc = max(0, int(tokens_a)) + max(0, int(tokens_b)) + max(0, int(tokens_c))
    input_limit = max(2048, win - out_res - safety)
    remaining = max(0, input_limit - abc)
    budget_d = min(hard_cap, max(1200, int(remaining * ratio)))
    return {
        "context_window": win,
        "max_output_reserve": out_res,
        "safety_margin": safety,
        "input_limit": input_limit,
        "remaining_raw": remaining,
        "budget_d": budget_d,
        "hard_cap_d": hard_cap,
    }


# ── 请求级内存 + 跨进程共享暂存池 ──

def _build_line_offsets(text: str) -> list[int]:
    offsets = [0]
    idx = 0
    while True:
        pos = text.find("\n", idx)
        if pos < 0:
            break
        offsets.append(pos + 1)
        idx = pos + 1
    return offsets


@dataclass
class ScratchEntry:
    buf_id: str
    source: str
    modality: str
    raw_text: str
    total_chars: int
    total_tokens: int
    line_offsets: list[int] = field(default_factory=list)
    outline_index: list[dict] = field(default_factory=list)
    json_cache: Any = None
    spill_path: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    created_ts: float = field(default_factory=time.time)

    def load_text(self) -> str:
        if self.raw_text:
            return self.raw_text
        if self.spill_path:
            p = Path(self.spill_path)
            if p.is_file():
                self.raw_text = p.read_text(encoding="utf-8", errors="replace")
                return self.raw_text
        return ""

    def get_lines(self) -> list[str]:
        return self.load_text().splitlines()

    def to_disk_dict(self, *, spill_bytes_limit: int = 2097152, spill_dir: Path | None = None, slug: str = "default") -> dict[str, Any]:
        txt = self.load_text()
        spill = self.spill_path
        inline_text = txt
        if spill_dir is not None and len(txt.encode("utf-8", errors="ignore")) > spill_bytes_limit:
            spill_file = spill_dir / f"spill_{slug}_{self.buf_id}.txt"
            spill_file.parent.mkdir(parents=True, exist_ok=True)
            spill_file.write_text(txt, encoding="utf-8")
            spill = str(spill_file)
            self.spill_path = spill
            inline_text = ""
        return {
            "buf_id": self.buf_id,
            "source": self.source,
            "modality": self.modality,
            "raw_text": inline_text,
            "spill_path": spill,
            "total_chars": self.total_chars,
            "total_tokens": self.total_tokens,
            "outline_index": self.outline_index,
            "meta": self.meta,
            "created_ts": self.created_ts,
        }

    @classmethod
    def from_disk_dict(cls, d: dict[str, Any]) -> "ScratchEntry":
        raw = str(d.get("raw_text") or "")
        spill = str(d.get("spill_path") or "")
        if not raw and spill and Path(spill).is_file():
            raw = Path(spill).read_text(encoding="utf-8", errors="replace")
        return cls(
            buf_id=str(d.get("buf_id") or ""),
            source=str(d.get("source") or ""),
            modality=str(d.get("modality") or "doc"),
            raw_text=raw,
            total_chars=int(d.get("total_chars") or len(raw)),
            total_tokens=int(d.get("total_tokens") or estimate_tokens(raw)),
            line_offsets=_build_line_offsets(raw) if raw else [],
            outline_index=list(d.get("outline_index") or []),
            spill_path=spill,
            meta=dict(d.get("meta") or {}),
            created_ts=float(d.get("created_ts") or time.time()),
        )


@dataclass
class ZoneDScratchpad:
    session_key: str
    agent_id: str = ""
    entries: dict[str, ScratchEntry] = field(default_factory=dict)
    next_tool_seq: int = 1
    next_user_seq: int = 0
    next_rag_seq: int = 0
    aged_steps_count: int = 0
    buffer_reads_count: int = 0
    updated_ts: float = field(default_factory=time.time)

    def alloc_id(self, kind: str = "tool") -> str:
        if kind == "user":
            bid = f"D_USER_{self.next_user_seq}"
            self.next_user_seq += 1
            return bid
        if kind == "rag":
            bid = f"D_RAG_{self.next_rag_seq}"
            self.next_rag_seq += 1
            return bid
        bid = f"D_TOOL_{self.next_tool_seq}"
        self.next_tool_seq += 1
        return bid

    def put(
        self,
        *,
        kind: str,
        source: str,
        modality: str,
        raw_text: str,
        outline_index: list[dict] | None = None,
        json_cache: Any = None,
        meta: dict[str, Any] | None = None,
        cfg: dict | None = None,
        persist_shared: bool = True,
    ) -> ScratchEntry:
        bid = self.alloc_id(kind)
        entry = ScratchEntry(
            buf_id=bid,
            source=source,
            modality=modality,
            raw_text=raw_text,
            total_chars=len(raw_text),
            total_tokens=estimate_tokens(raw_text),
            line_offsets=_build_line_offsets(raw_text),
            outline_index=list(outline_index or []),
            json_cache=json_cache,
            meta=dict(meta or {}),
            created_ts=time.time(),
        )
        self.entries[bid] = entry
        self.updated_ts = time.time()
        if persist_shared and self.session_key:
            self.sync_to_shared_storage(cfg)
        return entry

    def get(self, buf_id: str) -> ScratchEntry | None:
        if buf_id in self.entries:
            return self.entries[buf_id]
        for k, v in self.entries.items():
            if k.lower() == str(buf_id or "").strip().lower():
                return v
        return None

    def sync_to_shared_storage(self, cfg: dict | None = None) -> None:
        ncfg = normalize_config(cfg)
        spill_bytes = max(65536, int(ncfg.get("zone_d_spill_disk_bytes") or 2097152))
        scope, sid = split_session_key(self.session_key, self.agent_id)
        slug = session_slug(sid)
        sdir = _scratch_dir(scope)
        fpath = sdir / f"scratch_{slug}.json"
        payload = {
            "version": 1,
            "session_key": self.session_key,
            "updated_ts": self.updated_ts,
            "next_tool_seq": self.next_tool_seq,
            "next_user_seq": self.next_user_seq,
            "next_rag_seq": self.next_rag_seq,
            "entries": {
                k: v.to_disk_dict(spill_bytes_limit=spill_bytes, spill_dir=sdir, slug=slug)
                for k, v in self.entries.items()
            },
        }
        _atomic_write_json(fpath, payload)

    def spilled_summaries(self) -> list[dict[str, Any]]:
        out = []
        for e in self.entries.values():
            m = e.meta or {}
            out.append({
                "buf_id": e.buf_id,
                "source": e.source,
                "modality": e.modality,
                "modality_label": _MODALITY_LABELS.get(e.modality, e.modality),
                "raw_tokens": e.total_tokens,
                "compressed_tokens": int(m.get("compressed_tokens") or 0),
                "saved_tokens": int(m.get("saved_tokens") or 0),
                "saved_pct": float(m.get("saved_pct") or 0.0),
                "total_chars": e.total_chars,
            })
        return out


def set_active_scratchpad(pad: ZoneDScratchpad | None) -> ZoneDScratchpad | None:
    prev = getattr(_ACTIVE_PAD_TL, "pad", None)
    _ACTIVE_PAD_TL.pad = pad
    return prev


def get_active_scratchpad() -> ZoneDScratchpad | None:
    return getattr(_ACTIVE_PAD_TL, "pad", None)


def get_or_create_scratchpad(session_key: str, agent_id: str = "") -> ZoneDScratchpad:
    sk = str(session_key or "").strip() or f"{agent_id or 'default'}:default"
    with _SCRATCH_LOCK:
        pad = _SCRATCH_CACHE.get(sk)
        if pad is None:
            pad = ZoneDScratchpad(session_key=sk, agent_id=agent_id)
            _SCRATCH_CACHE[sk] = pad
        return pad


def load_scratchpad_with_disk_fallback(session_key: str, agent_id: str = "") -> ZoneDScratchpad:
    sk = str(session_key or "").strip() or f"{agent_id or 'default'}:default"
    with _SCRATCH_LOCK:
        mem_pad = _SCRATCH_CACHE.get(sk)
        fpath = _scratch_file(sk, agent_id)
        if fpath.is_file():
            try:
                disk = json.loads(fpath.read_text(encoding="utf-8"))
                disk_ts = float(disk.get("updated_ts") or 0.0)
                if mem_pad is None or disk_ts > mem_pad.updated_ts or (
                    isinstance(disk.get("entries"), dict) and len(disk["entries"]) > len(mem_pad.entries)
                ):
                    pad = ZoneDScratchpad(
                        session_key=sk,
                        agent_id=agent_id,
                        next_tool_seq=int(disk.get("next_tool_seq") or 1),
                        next_user_seq=int(disk.get("next_user_seq") or 0),
                        next_rag_seq=int(disk.get("next_rag_seq") or 0),
                        updated_ts=disk_ts or time.time(),
                    )
                    for k, v in (disk.get("entries") or {}).items():
                        if isinstance(v, dict):
                            pad.entries[k] = ScratchEntry.from_disk_dict(v)
                    if mem_pad is not None:
                        pad.aged_steps_count = mem_pad.aged_steps_count
                        pad.buffer_reads_count = mem_pad.buffer_reads_count
                    _SCRATCH_CACHE[sk] = pad
                    return pad
            except Exception:
                pass
        if mem_pad is not None:
            return mem_pad
        tl_pad = get_active_scratchpad()
        if tl_pad is not None:
            return tl_pad
        pad = ZoneDScratchpad(session_key=sk, agent_id=agent_id)
        _SCRATCH_CACHE[sk] = pad
        return pad


def clear_turn_scratch(session_key: str, agent_id: str = "", *, ttl_seconds: int = 900) -> int:
    """本轮结束时释放内存暂存池并销毁共享 scratch 文件，同时巡检过期残留。"""
    sk = str(session_key or "").strip()
    removed = 0
    with _SCRATCH_LOCK:
        pad = _SCRATCH_CACHE.pop(sk, None)
        if pad is not None:
            for e in pad.entries.values():
                if e.spill_path:
                    try:
                        Path(e.spill_path).unlink(missing_ok=True)
                    except Exception:
                        pass
            removed += len(pad.entries)

        if sk:
            scope, sid = split_session_key(sk, agent_id)
            slug = session_slug(sid)
            sdir = _scratch_dir(scope)
            for p in [sdir / f"scratch_{slug}.json", *sdir.glob(f"spill_{slug}_*.txt")]:
                try:
                    if p.exists():
                        p.unlink()
                        removed += 1
                except Exception:
                    pass

        # TTL 巡检：清理内存与磁盘中超过 ttl_seconds 的陈旧临时文件
        now = time.time()
        stale_keys = [k for k, v in _SCRATCH_CACHE.items() if (now - v.updated_ts) > ttl_seconds]
        for k in stale_keys:
            _SCRATCH_CACHE.pop(k, None)
        try:
            root = _plugin_storage_root()
            for f in root.glob(f"*/{PLUGIN_KEY}/scratch_*.json"):
                try:
                    if (now - f.stat().st_mtime) > ttl_seconds:
                        f.unlink()
                except Exception:
                    pass
            for f in root.glob(f"*/{PLUGIN_KEY}/spill_*.txt"):
                try:
                    if (now - f.stat().st_mtime) > ttl_seconds:
                        f.unlink()
                except Exception:
                    pass
        except Exception:
            pass
    return removed


# ── 指令剥离 & 模态嗅探器 ──

def _extract_delivered_files(text: str) -> tuple[str, list[str]]:
    delivered: list[str] = []
    kept: list[str] = []
    for ln in (text or "").splitlines():
        if ln.startswith("[交付文件]"):
            delivered.append(ln)
        else:
            kept.append(ln)
    return "\n".join(kept), delivered


def split_user_instruction_and_payload(text: str) -> tuple[str, str, str]:
    """剥离用户粘贴长正文首尾的短提问/约束指令，防止压缩正文时丢失用户问题。"""
    s = str(text or "")
    if len(s) < 600:
        return "", s, ""

    # 1) 检查是否存在巨型代码块（>= 1000 字符且占比较高）
    fences = list(_CODE_FENCE_RE.finditer(s))
    if fences:
        largest = max(fences, key=lambda m: len(m.group(0)))
        if len(largest.group(0)) >= 1000 and len(largest.group(0)) >= len(s) * 0.45:
            before = s[:largest.start()].strip()
            after = s[largest.end():].strip()
            if len(before) <= 600 and len(after) <= 600 and (before or after):
                return before, largest.group(0), after

    lines = s.splitlines()
    if len(lines) < 6:
        return "", s, ""

    def _is_payload_line(ln: str) -> bool:
        st = ln.strip()
        if not st:
            return False
        if st.startswith(("{", "[", "|", "```")) or _LOG_PREFIX_RE.match(st) or _CODE_SIG_RE.match(st) or _CODE_IMPORT_RE.match(st):
            return True
        return False

    head_lines: list[str] = []
    head_chars = 0
    start_idx = 0
    for idx, ln in enumerate(lines[:10]):
        st = ln.strip()
        if idx > 0 and _is_payload_line(ln):
            break
        if len(st) > 220 or head_chars + len(ln) > 420:
            break
        if idx == 0 and len(st) <= 220 and (_INSTRUCTION_HINT_RE.search(st) or st.endswith((":", "："))):
            head_lines.append(ln)
            head_chars += len(ln) + 1
            start_idx = idx + 1
        elif head_lines and (not st or (_INSTRUCTION_HINT_RE.search(st) and not _is_payload_line(ln))):
            head_lines.append(ln)
            head_chars += len(ln) + 1
            start_idx = idx + 1
        else:
            break

    tail_lines: list[str] = []
    tail_chars = 0
    end_idx = len(lines)
    for idx in range(len(lines) - 1, max(start_idx, len(lines) - 8) - 1, -1):
        ln = lines[idx]
        st = ln.strip()
        if not st:
            if tail_lines:
                tail_lines.append(ln)
                end_idx = idx
            continue
        if _is_payload_line(ln) or len(st) > 220 or tail_chars + len(ln) > 420:
            break
        if _INSTRUCTION_HINT_RE.search(st):
            tail_lines.append(ln)
            tail_chars += len(ln) + 1
            end_idx = idx
        else:
            break
    tail_lines.reverse()

    head_txt = "\n".join(head_lines).strip()
    tail_txt = "\n".join(tail_lines).strip()
    body = "\n".join(lines[start_idx:end_idx]).strip()
    if len(body) < 400:
        return "", s, ""
    return head_txt, body, tail_txt


def _try_parse_json(text: str) -> Any | None:
    st = (text or "").strip()
    if not st:
        return None
    if st.startswith("```"):
        m = _CODE_FENCE_RE.match(st)
        if m:
            st = m.group(2).strip()
    if not ((st.startswith("{") and st.endswith("}")) or (st.startswith("[") and st.endswith("]"))):
        return None
    try:
        return json.loads(st)
    except Exception:
        return None


def _is_markdown_table(lines: list[str]) -> bool:
    pipe_lines = sum(1 for ln in lines[:120] if ln.strip().startswith("|") and ln.strip().endswith("|") and ln.count("|") >= 3)
    return pipe_lines >= 6


def sniff_modality(text: str) -> str:
    """毫秒级模态嗅探：json | log | code | doc。"""
    s = (text or "").strip()
    if not s:
        return "doc"
    if _try_parse_json(s) is not None:
        return "json"

    sample = s[:6000]
    lines = sample.splitlines()
    if _is_markdown_table(lines):
        return "json"

    all_lines = s.splitlines()
    if len(all_lines) >= 20:
        prefix_hits = sum(1 for ln in lines[:80] if _LOG_PREFIX_RE.match(ln))
        ratio = prefix_hits / max(1, min(len(lines), 80))
        doc_headings = sum(
            1 for ln in lines[:100]
            if ln.strip() and len(ln.strip()) <= 72 and _DOC_HEADING_RE.match(ln.strip())
        )
        stack_hits = sum(
            1 for ln in lines[:120]
            if re.search(r"\b(?:Traceback \(most recent call last\)|Exception:|ERROR|FATAL|CRITICAL|Caused by:)\b|\bat\s+\S+:\d+", ln)
        )
        if ratio >= 0.25 or "Traceback (most recent call last)" in sample or (stack_hits >= 3 and doc_headings < 2):
            return "log"

    # Code detection
    fence_m = _CODE_FENCE_RE.search(sample)
    if fence_m and len(fence_m.group(2).splitlines()) >= 12:
        return "code"
    sig_hits = sum(1 for ln in lines[:100] if _CODE_SIG_RE.match(ln) or _CODE_IMPORT_RE.match(ln))
    brace_hits = sum(1 for ln in lines[:100] if ln.rstrip().endswith(("{", "};", ";")))
    if sig_hits >= 3 or (sig_hits >= 1 and brace_hits >= 8) or brace_hits >= 14:
        return "code"

    return "doc"


# ── 四大专用确定性压缩通道 ──

def _compact_json_item(item: Any, max_val_chars: int = 220) -> str:
    if isinstance(item, dict):
        shrunk = {}
        for k, v in list(item.items())[:20]:
            if isinstance(v, str) and len(v) > max_val_chars:
                shrunk[k] = v[:max_val_chars] + f"...(共{len(v)}字)"
            elif isinstance(v, (dict, list)):
                raw_v = json.dumps(v, ensure_ascii=False)
                shrunk[k] = v if len(raw_v) <= max_val_chars else (raw_v[:max_val_chars] + "...")
            else:
                shrunk[k] = v
        if len(item) > 20:
            shrunk["__more_keys__"] = f"+{len(item) - 20} fields"
        return json.dumps(shrunk, ensure_ascii=False)
    raw = json.dumps(item, ensure_ascii=False)
    return raw if len(raw) <= max_val_chars * 2 else (raw[:max_val_chars * 2] + "...")


def _compress_markdown_table(text: str, query: str, buf_id: str, target_tokens: int) -> tuple[str, list[dict]]:
    lines = text.splitlines()
    table_lines = [ln for ln in lines if ln.strip().startswith("|")]
    if len(table_lines) < 4:
        return _compress_doc_body(text, query, buf_id, target_tokens)
    header = table_lines[0]
    sep = table_lines[1] if len(table_lines) > 1 and set(table_lines[1].replace("|", "").replace("-", "").replace(":", "").strip()) == set() else ""
    data_rows = table_lines[2:] if sep else table_lines[1:]
    cols = [c.strip() for c in header.strip().strip("|").split("|")]
    q_terms = extract_terms(query)
    scored: list[tuple[int, int, str]] = []
    for idx, row in enumerate(data_rows):
        hit = len(q_terms & extract_terms(row)) if q_terms else 0
        scored.append((hit, idx, row))
    if q_terms and any(h > 0 for h, _, _ in scored):
        top = sorted(scored, key=lambda x: (-x[0], x[1]))[:5]
        picked = sorted(top, key=lambda x: x[1])
        pick_note = f"匹配提问的高相关样本 (展示 {len(picked)}/{len(data_rows)} 行)"
    else:
        idxs = list(range(min(3, len(data_rows))))
        if len(data_rows) > 4:
            idxs.append(len(data_rows) - 1)
        picked = [(0, i, data_rows[i]) for i in idxs]
        pick_note = f"首尾代表样本 (展示 {len(picked)}/{len(data_rows)} 行)"

    parts = [
        f"- 表格列结构 ({len(cols)} 列): {', '.join(cols[:15])}",
        f"- 总行数: {len(data_rows)} 行",
        f"- {pick_note}:",
        header,
    ]
    if sep:
        parts.append(sep)
    for _, idx, row in picked:
        parts.append(f"{row}  <!-- row={idx + 1} -->")
    parts.append(f"- 精读路标: 如需查看指定行或关键词行，调用 `read_zone_d_buffer(buf_id=\"{buf_id}\", keyword=\"...\", line_range=\"1-50\")`")
    body = "\n".join(parts)
    if estimate_tokens(body) > target_tokens:
        body = body[: max(400, int(target_tokens * 1.4))] + f"\n... [已按预算收紧，完整表见 {buf_id}]"
    return body, [{"title": "Markdown Table", "line_start": 1, "line_end": len(lines), "tokens": estimate_tokens(text)}]


def _compress_json(text: str, query: str, buf_id: str, target_tokens: int) -> tuple[str, list[dict], Any]:
    data = _try_parse_json(text)
    if data is None:
        body, outline = _compress_markdown_table(text, query, buf_id, target_tokens)
        return body, outline, None

    items: list[Any] = []
    list_label = "root[]"
    scalar_meta: dict[str, Any] = {}

    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        best_key = ""
        best_len = -1
        for k, v in data.items():
            if isinstance(v, list) and len(v) > best_len:
                best_key = k
                best_len = len(v)
            elif not isinstance(v, (list, dict)):
                scalar_meta[k] = v
        if best_key:
            items = data[best_key]
            list_label = f"{best_key}[]"
        else:
            # 超大嵌套字典：按顶层 key 拆分摘要
            q_terms = extract_terms(query)
            scored_kv = []
            for idx, (k, v) in enumerate(data.items()):
                v_str = json.dumps(v, ensure_ascii=False)
                hit = len(q_terms & extract_terms(f"{k} {v_str[:1200]}")) if q_terms else 0
                scored_kv.append((hit, idx, k, v_str))
            scored_kv.sort(key=lambda x: (-x[0], x[1]))
            lines = [f"- JSON 对象顶层键 ({len(data)} 个): {', '.join(list(data.keys())[:25])}"]
            used_tk = estimate_tokens(lines[0])
            for _, _, k, v_str in scored_kv:
                snippet = v_str if len(v_str) <= 400 else (v_str[:400] + f"...(共{len(v_str)}字)")
                ln = f"  - `{k}`: {snippet}"
                ltk = estimate_tokens(ln)
                if used_tk + ltk > max(300, target_tokens - 120):
                    break
                lines.append(ln)
                used_tk += ltk
            lines.append(f"- 精读路标: 调用 `read_zone_d_buffer(buf_id=\"{buf_id}\", keyword=\"字段名\")` 或 `offset` 查看明细")
            return "\n".join(lines), [{"title": "JSON Object", "line_start": 1, "line_end": len(text.splitlines()), "tokens": estimate_tokens(text)}], data

    # 列表类型分析
    total_cnt = len(items)
    field_names: list[str] = []
    seen_fields: set[str] = set()
    enum_counts: dict[str, dict[str, int]] = {}
    num_stats: dict[str, list[float]] = {}

    for it in items[:1000]:
        if isinstance(it, dict):
            for k, v in it.items():
                if k not in seen_fields and len(field_names) < 25:
                    seen_fields.add(k)
                    field_names.append(k)
                if isinstance(v, (str, bool)) and len(str(v)) <= 32:
                    bucket = enum_counts.setdefault(k, {})
                    if len(bucket) <= 14:
                        sv = str(v)
                        bucket[sv] = bucket.get(sv, 0) + 1
                elif isinstance(v, (int, float)) and not isinstance(v, bool):
                    st = num_stats.setdefault(k, [float(v), float(v), float(v), 1.0])
                    if len(num_stats) <= 6:
                        fv = float(v)
                        st[0] = min(st[0], fv)
                        st[1] = max(st[1], fv)
                        st[2] += fv
                        st[3] += 1.0

    # 只保留有聚合区分度（唯一值 2~12 且出现过重复）的枚举字段
    dist_strs: list[str] = []
    for k, bucket in enum_counts.items():
        if 1 <= len(bucket) <= 12 and sum(bucket.values()) >= 3 and (len(bucket) < total_cnt or total_cnt <= 12):
            top_kv = sorted(bucket.items(), key=lambda kv: -kv[1])[:8]
            dist_strs.append(f"{k}={{{', '.join(f'{kk}:{vv}' for kk, vv in top_kv)}}}")
        if len(dist_strs) >= 4:
            break
    for k, st in list(num_stats.items())[:2]:
        if k.lower() not in ("id", "index", "idx", "page"):
            dist_strs.append(f"{k}[min={st[0]:g}, max={st[1]:g}, sum={st[2]:g}]")

    q_terms = extract_terms(query)
    scored_items: list[tuple[int, int, Any]] = []
    for idx, it in enumerate(items):
        if q_terms:
            txt_s = json.dumps(it, ensure_ascii=False)[:1000]
            hit = len(q_terms & extract_terms(txt_s))
        else:
            hit = 0
        scored_items.append((hit, idx, it))

    if q_terms and any(h > 0 for h, _, _ in scored_items):
        chosen = sorted(sorted(scored_items, key=lambda x: (-x[0], x[1]))[:5], key=lambda x: x[1])
        sample_title = f"匹配提问的高相关样本 (共展示 {len(chosen)}/{total_cnt} 条)"
    else:
        idxs = list(range(min(3, total_cnt)))
        if total_cnt > 4:
            idxs.append(total_cnt - 1)
        chosen = [(0, i, items[i]) for i in idxs]
        sample_title = f"首尾代表样本 (共展示 {len(chosen)}/{total_cnt} 条)"

    lines = []
    if scalar_meta:
        meta_s = ", ".join(f"{k}={v}" for k, v in list(scalar_meta.items())[:8])
        lines.append(f"- 顶层元信息: {meta_s}")
    lines.append(f"- 数据结构: `{list_label}` 共 {total_cnt} 条记录" + (f"，字段: {', '.join(field_names)}" if field_names else ""))
    if dist_strs:
        lines.append(f"- 全量分布统计: {' | '.join(dist_strs)}")
    lines.append(f"- {sample_title}:")

    budget_chars = max(500, int(target_tokens * 1.4))
    cur_chars = sum(len(x) + 1 for x in lines)
    shown = 0
    for _, idx, it in chosen:
        row_s = f"  [idx={idx}] {_compact_json_item(it)}"
        if shown > 0 and cur_chars + len(row_s) > budget_chars - 180:
            break
        lines.append(row_s)
        cur_chars += len(row_s) + 1
        shown += 1

    if total_cnt > shown:
        lines.append(f"  ... (其余 {total_cnt - shown} 条已折叠暂存至内存句柄 `{buf_id}`)")
    filter_hint = "json_filter=\"status=...\"" if enum_counts else f"json_filter=\"{list_label.rstrip('[]')}[0:10]\""
    lines.append(f"- 精读路标: 如需筛选条件或翻页查看明细，请调用 `read_zone_d_buffer(buf_id=\"{buf_id}\", {filter_hint}, offset=0)`")
    outline = [{"title": f"{list_label} ({total_cnt} items)", "line_start": 1, "line_end": len(text.splitlines()), "tokens": estimate_tokens(text)}]
    return "\n".join(lines), outline, data


def _norm_log_sig(line: str) -> str:
    s = _LOG_NORM_TS_RE.sub("<TS>", line)
    s = _LOG_NORM_UUID_RE.sub("<UUID>", s)
    s = _LOG_NORM_HEX_RE.sub("<HEX>", s)
    s = _LOG_NORM_NUM_RE.sub("<N>", s)
    return re.sub(r"\s+", " ", s.strip())[:160]


def _compress_log(text: str, query: str, buf_id: str, target_tokens: int) -> tuple[str, list[dict]]:
    clean_text = _ANSI_RE.sub("", text)
    raw_lines = clean_text.splitlines()
    n = len(raw_lines)
    if n == 0:
        return "", []

    # 1. 识别关键锚点区间（1-based 行号转为 0-based 下标）
    keep_idx: set[int] = set()
    for i in range(min(20, n)):
        keep_idx.add(i)
    for i in range(max(0, n - 30), n):
        keep_idx.add(i)

    err_centers = [i for i, ln in enumerate(raw_lines) if _LOG_ERROR_RE.search(ln)]
    if len(err_centers) > 12:
        # 优先保留首例异常和最后 4 处异常窗口
        selected_errs = err_centers[:2] + err_centers[-4:]
    else:
        selected_errs = err_centers
    for c in selected_errs:
        for i in range(max(0, c - 5), min(n, c + 6)):
            keep_idx.add(i)

    q_terms = extract_terms(query)
    if q_terms:
        q_hits = []
        for i, ln in enumerate(raw_lines):
            if i in keep_idx:
                continue
            ov = len(q_terms & extract_terms(ln))
            if ov > 0:
                q_hits.append((ov, i))
        for _, c in sorted(q_hits, key=lambda x: (-x[0], -x[1]))[:6]:
            for i in range(max(0, c - 2), min(n, c + 3)):
                keep_idx.add(i)

    # 2. 按顺序输出，非连续间隙内部做重复指纹折叠提示
    out_lines: list[str] = [
        f"- 日志总览: 共 {n} 行，命中异常关键词 {len(err_centers)} 处；保留头部环境(L1-20)、异常焦距(±5行)与尾部收尾(最后30行)。"
    ]
    sorted_idx = sorted(keep_idx)
    prev_i = -1
    for i in sorted_idx:
        if prev_i >= 0 and i > prev_i + 1:
            gap_start = prev_i + 2  # 1-based
            gap_end = i  # 1-based
            out_lines.append(
                f"... [已折叠日志 L{gap_start}-L{gap_end} 共 {i - prev_i - 1} 行 → "
                f"read_zone_d_buffer(buf_id=\"{buf_id}\", line_range=\"{gap_start}-{gap_end}\")] ..."
            )
        # 在已保留区内部，如果连续 >=3 行指纹相同也折叠
        out_lines.append(f"L{i + 1}: {raw_lines[i]}")
        prev_i = i

    # 折叠连续相似行
    deduped: list[str] = [out_lines[0]]
    run_sig = ""
    run_items: list[str] = []

    def _flush_run():
        if not run_items:
            return
        if len(run_items) >= 4:
            deduped.append(run_items[0])
            l_first = run_items[1].split(":", 1)[0]
            l_last = run_items[-1].split(":", 1)[0]
            deduped.append(f"... [同类日志连续重复 {len(run_items) - 1} 行已折叠: {l_first}-{l_last}] ...")
        else:
            deduped.extend(run_items)

    for ln in out_lines[1:]:
        if ln.startswith("L"):
            body_part = ln.split(":", 1)[1] if ":" in ln else ln
            sig = _norm_log_sig(body_part)
            if sig == run_sig:
                run_items.append(ln)
            else:
                _flush_run()
                run_sig = sig
                run_items = [ln]
        else:
            _flush_run()
            run_sig = ""
            run_items = []
            deduped.append(ln)
    _flush_run()

    deduped.append(f"- 精读路标: 如需搜索具体错误码或查看完整堆栈区间，调用 `read_zone_d_buffer(buf_id=\"{buf_id}\", keyword=\"...\", line_range=\"...\")`")
    result = "\n".join(deduped)

    # 预算对齐：若仍超标则优先收紧中段行，保护头尾和最后一组异常
    if estimate_tokens(result) > target_tokens:
        char_cap = max(600, int(target_tokens * 1.45))
        head_s = "\n".join(deduped[:16])
        tail_s = "\n".join(deduped[-26:])
        if len(head_s) + len(tail_s) + 120 <= char_cap:
            mid_budget = char_cap - len(head_s) - len(tail_s) - 100
            mid_lines = deduped[16:-26]
            mid_keep: list[str] = []
            used = 0
            for ln in mid_lines:
                if _LOG_ERROR_RE.search(ln) or used + len(ln) + 1 <= mid_budget:
                    if used + len(ln) + 1 > mid_budget and len(mid_keep) > 0:
                        break
                    mid_keep.append(ln)
                    used += len(ln) + 1
            result = head_s + "\n" + ("\n".join(mid_keep) + "\n" if mid_keep else "... [中段日志已按预算折叠] ...\n") + tail_s
        else:
            half = max(300, char_cap // 2 - 60)
            result = result[:half] + f"\n... [日志中段已按预算折叠 → {buf_id}] ...\n" + result[-half:]

    outline = [{"title": f"日志共 {n} 行 / 异常锚点 {len(err_centers)} 处", "line_start": 1, "line_end": n, "tokens": estimate_tokens(text)}]
    return result, outline


def _compress_doc_body(text: str, query: str, buf_id: str, target_tokens: int) -> tuple[str, list[dict]]:
    lines = text.splitlines()
    n = len(lines)

    # 1. 提取目录骨架 outline_index
    outline: list[dict] = []
    for idx, ln in enumerate(lines, 1):
        st = ln.strip()
        if st and len(st) <= 72 and _DOC_HEADING_RE.match(st):
            outline.append({"title": st[:60], "line_start": idx, "line_end": idx, "tokens": 0})
    for i, item in enumerate(outline):
        nxt = outline[i + 1]["line_start"] - 1 if i + 1 < len(outline) else n
        item["line_end"] = max(item["line_start"], nxt)
        item["tokens"] = estimate_tokens("\n".join(lines[item["line_start"] - 1 : item["line_end"]]))

    # 2. 按自然段切分为段块（120~380 tokens/块，记录行号区间）
    blocks: list[dict] = []
    cur_lines: list[str] = []
    cur_start = 1
    cur_heading = ""

    def _flush_block(end_line: int):
        nonlocal cur_lines, cur_start
        txt = "\n".join(cur_lines).strip()
        if txt:
            blocks.append({
                "idx": len(blocks) + 1,
                "heading": cur_heading,
                "line_start": cur_start,
                "line_end": end_line,
                "text": txt,
                "tokens": estimate_tokens(txt),
            })
        cur_lines = []

    for lineno, ln in enumerate(lines, 1):
        st = ln.strip()
        is_heading = bool(st and len(st) <= 72 and _DOC_HEADING_RE.match(st))
        if is_heading:
            if cur_lines:
                _flush_block(lineno - 1)
            cur_heading = st[:40]
            cur_start = lineno
            cur_lines = [ln]
            continue
        if not cur_lines:
            cur_start = lineno
        cur_lines.append(ln)
        if (not st and sum(len(x) for x in cur_lines) >= 350) or sum(len(x) for x in cur_lines) >= 900:
            _flush_block(lineno)
            cur_start = lineno + 1
    if cur_lines:
        _flush_block(n)

    if not blocks:
        blocks = [{"idx": 1, "heading": "", "line_start": 1, "line_end": n, "text": text, "tokens": estimate_tokens(text)}]

    # 3. 相关性打分 + 贪心选段 + 严格按原文顺序拼回
    q_terms = extract_terms(query)
    scored: list[tuple[float, int, dict]] = []
    for pos, blk in enumerate(blocks):
        ov = len(q_terms & extract_terms(blk["text"])) if q_terms else 0
        pos_bonus = 0.6 if pos == 0 else (0.3 if pos == len(blocks) - 1 else 0.0)
        scored.append((ov + pos_bonus, pos, blk))

    toc_lines: list[str] = []
    if outline:
        toc_items = [f"{o['title']}(L{o['line_start']}-L{o['line_end']}, ~{o['tokens']}tk)" for o in outline[:14]]
        if len(outline) > 14:
            toc_items.append(f"...共{len(outline)}节")
        toc_lines.append("- 文档结构目录: " + " | ".join(toc_items))
    else:
        toc_lines.append(f"- 文档总览: 共 {n} 行 / {len(blocks)} 段，约 {estimate_tokens(text)} tokens")

    header_tk = estimate_tokens("\n".join(toc_lines)) + 90
    seg_budget = max(350, target_tokens - header_tk)

    chosen_pos: set[int] = set()
    used_tk = 0
    for _, pos, blk in sorted(scored, key=lambda x: (-x[0], x[1])):
        btk = blk["tokens"]
        if not chosen_pos or used_tk + btk <= seg_budget:
            chosen_pos.add(pos)
            used_tk += btk
        if used_tk >= seg_budget:
            break

    ordered = [blocks[p] for p in sorted(chosen_pos)]
    out_parts = list(toc_lines)
    out_parts.append(f"- 高相关内容切片 (已选 {len(ordered)}/{len(blocks)} 段，按原文顺序还原):")

    prev_idx = 0
    for blk in ordered:
        if blk["idx"] > prev_idx + 1:
            skipped = blocks[prev_idx : blk["idx"] - 1]
            la = skipped[0]["line_start"]
            lb = skipped[-1]["line_end"]
            stk = sum(x["tokens"] for x in skipped)
            topic_hint = next((x["heading"] for x in skipped if x["heading"]), "")
            topic_str = f"，涉及: {topic_hint}" if topic_hint else ""
            out_parts.append(
                f"... [第 {prev_idx + 1}~{blk['idx'] - 1} 段 (L{la}-L{lb}, ~{stk} tk){topic_str} 已折叠 → "
                f"read_zone_d_buffer(buf_id=\"{buf_id}\", line_range=\"{la}-{lb}\")] ..."
            )
        txt = blk["text"]
        if len(ordered) == 1 and estimate_tokens(txt) > seg_budget:
            txt = txt[: max(400, int(seg_budget * 1.4))] + f"... [单段超长已截断，完整见 {buf_id}]"
        out_parts.append(f"[段{blk['idx']} L{blk['line_start']}-L{blk['line_end']}]\n{txt}")
        prev_idx = blk["idx"]

    if prev_idx < len(blocks):
        skipped = blocks[prev_idx:]
        la = skipped[0]["line_start"]
        lb = skipped[-1]["line_end"]
        stk = sum(x["tokens"] for x in skipped)
        out_parts.append(
            f"... [末尾第 {prev_idx + 1}~{len(blocks)} 段 (L{la}-L{lb}, ~{stk} tk) 已折叠 → "
            f"read_zone_d_buffer(buf_id=\"{buf_id}\", line_range=\"{la}-{lb}\")] ..."
        )

    out_parts.append(f"- 精读路标: 如需查阅上述折叠段落，调用 `read_zone_d_buffer(buf_id=\"{buf_id}\", keyword=\"...\", line_range=\"...\")`")
    return "\n\n".join(out_parts), outline


def _compress_code(text: str, query: str, buf_id: str, target_tokens: int) -> tuple[str, list[dict]]:
    lines = text.splitlines()
    n = len(lines)
    symbols: list[dict] = []
    imports: list[str] = []

    for idx, ln in enumerate(lines, 1):
        if idx <= 60 and _CODE_IMPORT_RE.match(ln):
            imports.append(f"L{idx}: {ln}")
        m = _CODE_SIG_RE.match(ln)
        if m:
            name = next((g for g in m.groups() if g), f"sym_{idx}")
            symbols.append({"name": name, "title": ln.strip()[:70], "line_start": idx, "line_end": idx})

    for i, sym in enumerate(symbols):
        sym["line_end"] = (symbols[i + 1]["line_start"] - 1) if i + 1 < len(symbols) else n
        sym["tokens"] = estimate_tokens("\n".join(lines[sym["line_start"] - 1 : sym["line_end"]]))

    if not symbols:
        return _compress_doc_body(text, query, buf_id, target_tokens)

    q_terms = extract_terms(query)
    q_low = (query or "").lower()
    # 找出提问直接点名或词项命中度高的符号体
    matched_syms: set[int] = set()
    for i, sym in enumerate(symbols):
        if sym["name"].lower() in q_low and len(sym["name"]) >= 2:
            matched_syms.add(i)
    if not matched_syms and q_terms:
        scored = []
        for i, sym in enumerate(symbols):
            body_s = "\n".join(lines[sym["line_start"] - 1 : min(sym["line_end"], sym["line_start"] + 40)])
            ov = len(q_terms & extract_terms(body_s))
            if ov > 0:
                scored.append((ov, i))
        for _, i in sorted(scored, key=lambda x: (-x[0], x[1]))[:2]:
            matched_syms.add(i)

    out_lines: list[str] = [f"- 代码结构大纲: 共 {n} 行，识别 {len(symbols)} 个顶层符号/语句块。"]
    if imports:
        out_lines.append("```text\n" + "\n".join(imports[:18]) + ("\n..." if len(imports) > 18 else "") + "\n```")

    used_tk = estimate_tokens("\n".join(out_lines))
    emitted_matched: set[int] = set()
    for i in sorted(matched_syms):
        sym = symbols[i]
        s_ln, e_ln = sym["line_start"], sym["line_end"]
        if used_tk + sym["tokens"] <= target_tokens - 140 or not emitted_matched:
            block = "\n".join(f"L{k}: {lines[k - 1]}" for k in range(s_ln, min(e_ln, s_ln + 120) + 1))
            out_lines.append(f"[匹配符号完整实现 `{sym['name']}` L{s_ln}-L{e_ln}]\n{block}")
            used_tk += min(sym["tokens"], estimate_tokens(block))
            emitted_matched.add(i)

    unmatched_indices = [i for i in range(len(symbols)) if i not in emitted_matched]
    for pos, i in enumerate(unmatched_indices):
        sym = symbols[i]
        s_ln, e_ln = sym["line_start"], sym["line_end"]
        sig_ln = lines[s_ln - 1]
        doc_next = lines[s_ln] if s_ln < n and lines[s_ln].strip().startswith(('"""', "'''", "//", "#", "/*")) else ""
        snippet = f"L{s_ln}: {sig_ln}" + (f"\nL{s_ln + 1}: {doc_next}" if doc_next else "")
        if e_ln > s_ln + 1:
            snippet += f"\n    # ... [实现体 L{s_ln + 1}-L{e_ln} 已折叠至 {buf_id}]"
        out_lines.append(snippet)
        used_tk += estimate_tokens(snippet)
        if used_tk >= target_tokens - 100 and pos < len(unmatched_indices) - 1:
            out_lines.append(f"... [后续 {len(unmatched_indices) - 1 - pos} 个符号已折叠 → {buf_id}] ...")
            break

    out_lines.append(f"- 精读路标: 如需查看某函数完整实现，调用 `read_zone_d_buffer(buf_id=\"{buf_id}\", line_range=\"起始-结束\", keyword=\"函数名\")`")
    return "\n\n".join(out_lines), symbols


# ── 对外统一入区压缩入口 ──

def guard_zone_d_input(
    *,
    pad: ZoneDScratchpad,
    kind: str,  # "user" | "rag" | "tool"
    source: str,
    raw_text: str,
    query: str = "",
    available_budget: int | None = None,
    cfg: dict | None = None,
) -> tuple[str, dict[str, Any]]:
    """进入 Zone D 前的统一准入门控：未超限 100% 直通；超限先存原件后压缩骨架。"""
    s = str(raw_text or "")
    raw_tk = estimate_tokens(s)
    ncfg = normalize_config(cfg)
    single_limit = (
        max(400, int(ncfg.get("zone_d_user_single_max_tokens") or 4000))
        if kind == "user"
        else max(400, int(ncfg.get("zone_d_tool_single_max_tokens") or 3000))
    )
    if available_budget is not None and available_budget > 0:
        allowed = min(single_limit, max(600, int(available_budget)))
    else:
        allowed = single_limit

    if raw_tk <= allowed or not s.strip():
        return s, {
            "compressed": False,
            "kind": kind,
            "source": source,
            "raw_tokens": raw_tk,
            "compressed_tokens": raw_tk,
            "saved_tokens": 0,
            "saved_pct": 0.0,
            "buf_id": "",
            "modality": "",
        }

    # 剥离保护交付文件行或用户输入首尾指令
    delivered_lines: list[str] = []
    head_instr, payload_body, tail_instr = "", s, ""
    if kind == "tool":
        payload_body, delivered_lines = _extract_delivered_files(s)
    elif kind == "user":
        head_instr, payload_body, tail_instr = split_user_instruction_and_payload(s)

    modality = sniff_modality(payload_body or s)
    reserved_instr_tk = estimate_tokens(head_instr) + estimate_tokens(tail_instr) + estimate_tokens("\n".join(delivered_lines)) + 80
    target_tk = max(350, allowed - reserved_instr_tk)

    # 先预分配 buf_id 用于生成内部路标，再写入暂存池
    preview_bid = pad.alloc_id(kind)
    eff_query = query or f"{head_instr}\n{tail_instr}".strip()
    outline: list[dict] = []
    j_cache: Any = None

    if modality == "json":
        comp_body, outline, j_cache = _compress_json(payload_body or s, eff_query, preview_bid, target_tk)
    elif modality == "log":
        comp_body, outline = _compress_log(payload_body or s, eff_query, preview_bid, target_tk)
    elif modality == "code":
        comp_body, outline = _compress_code(payload_body or s, eff_query, preview_bid, target_tk)
    else:
        comp_body, outline = _compress_doc_body(payload_body or s, eff_query, preview_bid, target_tk)

    mod_label = _MODALITY_LABELS.get(modality, modality)
    parts: list[str] = []
    if head_instr:
        parts.append(f"【用户提问/指令】{head_instr}")

    # 创建实际 ScratchEntry（回填预分配好的 preview_bid）
    raw_stored = payload_body if (kind == "user" and (head_instr or tail_instr) and len(payload_body) > 400) else s
    raw_stored_tk = estimate_tokens(raw_stored)
    comp_preview_tk = estimate_tokens(comp_body) + 45
    saved_tk = max(0, raw_tk - (comp_preview_tk + estimate_tokens(head_instr) + estimate_tokens(tail_instr)))
    saved_pct = round((saved_tk / raw_tk) * 100, 1) if raw_tk > 0 else 0.0

    header = (
        f"[Zone D 压缩视图 | 句柄: {preview_bid} | 模态: {mod_label} | "
        f"原文: {len(raw_stored)} 字符 (~{raw_stored_tk} tok) → 骨架: ~{comp_preview_tk} tok (节省 {saved_pct}%)]"
    )
    parts.append(f"{header}\n{comp_body}")
    if tail_instr:
        parts.append(f"【用户补充提问/要求】{tail_instr}")
    if delivered_lines:
        parts.append("\n".join(delivered_lines))

    final_view = "\n\n".join(parts)
    final_tk = estimate_tokens(final_view)
    actual_saved = max(0, raw_tk - final_tk)
    actual_pct = round((actual_saved / raw_tk) * 100, 1) if raw_tk > 0 else 0.0

    # 如果极端情况下压缩结果反而没缩小，兜底安全头尾截取
    if final_tk >= raw_tk:
        half_c = max(300, int(allowed * 0.6))
        final_view = (
            f"{header}\n{raw_stored[:half_c]}\n\n... [中间已按预算折叠，完整内容请调 read_zone_d_buffer(buf_id=\"{preview_bid}\")] ...\n\n{raw_stored[-half_c:]}"
        )
        if tail_instr:
            final_view += f"\n\n【用户补充提问/要求】{tail_instr}"
        if delivered_lines:
            final_view += "\n" + "\n".join(delivered_lines)
        final_tk = estimate_tokens(final_view)
        actual_saved = max(0, raw_tk - final_tk)
        actual_pct = round((actual_saved / raw_tk) * 100, 1) if raw_tk > 0 else 0.0

    entry = ScratchEntry(
        buf_id=preview_bid,
        source=source,
        modality=modality,
        raw_text=raw_stored,
        total_chars=len(raw_stored),
        total_tokens=raw_stored_tk,
        line_offsets=_build_line_offsets(raw_stored),
        outline_index=outline,
        json_cache=j_cache,
        meta={
            "compressed_tokens": final_tk,
            "saved_tokens": actual_saved,
            "saved_pct": actual_pct,
            "full_input_tokens": raw_tk,
        },
        created_ts=time.time(),
    )
    pad.entries[preview_bid] = entry
    pad.updated_ts = time.time()
    if pad.session_key:
        pad.sync_to_shared_storage(ncfg)

    return final_view, {
        "compressed": True,
        "kind": kind,
        "source": source,
        "buf_id": preview_bid,
        "modality": modality,
        "modality_label": mod_label,
        "raw_tokens": raw_tk,
        "compressed_tokens": final_tk,
        "saved_tokens": actual_saved,
        "saved_pct": actual_pct,
    }


# ── ②-B 句柄游标切片精读执行器 ──

def execute_read_zone_d_buffer(
    args: dict[str, Any] | None,
    *,
    session_key: str = "",
    agent_id: str = "",
    cfg: dict | None = None,
) -> str:
    ncfg = normalize_config(cfg)
    a = args if isinstance(args, dict) else {}
    buf_id = str(a.get("buf_id") or "").strip()
    line_range = str(a.get("line_range") or "").strip()
    keyword = str(a.get("keyword") or "").strip()
    json_filter = str(a.get("json_filter") or "").strip()
    offset = max(0, int(a.get("offset") or 0))
    def_tk = int(ncfg.get("zone_d_read_default_tokens") or 2000)
    hard_tk = min(3500, max(400, int(ncfg.get("zone_d_read_hard_max_tokens") or 3500)))
    max_tokens = min(hard_tk, max(250, int(a.get("max_tokens") or def_tk)))

    pad = load_scratchpad_with_disk_fallback(session_key, agent_id)
    if not buf_id:
        avail = ", ".join(pad.entries.keys()) or "当前无暂存句柄"
        return f"缺少参数 buf_id。当前可用句柄: {avail}"
    entry = pad.get(buf_id)
    if entry is None:
        avail = ", ".join(pad.entries.keys()) or "空（未触发超限压缩或已清理）"
        return f"未找到暂存句柄「{buf_id}」。当前本轮可用句柄: {avail}"

    pad.buffer_reads_count += 1
    raw = entry.load_text()
    lines = raw.splitlines()
    head_tag = f"[{entry.buf_id} | 来源: {entry.source} | 模态: {_MODALITY_LABELS.get(entry.modality, entry.modality)} | 总计 {len(lines)} 行 / {entry.total_tokens} tok]"

    # 1. JSON 过滤 / 下标切片模式
    if json_filter:
        data = entry.json_cache if entry.json_cache is not None else _try_parse_json(raw)
        if data is not None:
            items: list[Any] = []
            if isinstance(data, list):
                items = data
            elif isinstance(data, dict):
                best_k = max((k for k, v in data.items() if isinstance(v, list)), key=lambda k: len(data[k]), default="")
                if best_k:
                    items = data[best_k]
            if items:
                m_slice = re.search(r"\[(\d*):(\d*)\]", json_filter)
                matched: list[tuple[int, Any]] = []
                if m_slice:
                    s_i = int(m_slice.group(1) or 0)
                    e_i = int(m_slice.group(2) or len(items))
                    matched = [(i, items[i]) for i in range(max(0, s_i), min(len(items), e_i))]
                else:
                    m_op = re.match(r"^\s*([A-Za-z0-9_.\-]+)\s*(!=|==|=|~)\s*(.+?)\s*$", json_filter)
                    if m_op:
                        fk, op, fv = m_op.group(1), m_op.group(2), m_op.group(3).strip("\"'")
                        fv_low = fv.lower()
                        for i, it in enumerate(items):
                            if not isinstance(it, dict):
                                continue
                            val_s = str(it.get(fk, "")).lower()
                            ok = (val_s != fv_low) if op == "!=" else ((fv_low in val_s) if op == "~" else (val_s == fv_low))
                            if ok:
                                matched.append((i, it))
                    else:
                        kw_low = json_filter.lower()
                        for i, it in enumerate(items):
                            if kw_low in json.dumps(it, ensure_ascii=False).lower():
                                matched.append((i, it))
                if not matched:
                    return f"{head_tag}\n未找到匹配条件 `{json_filter}` 的记录（总记录数 {len(items)}）。"
                sub = matched[offset:]
                picked_rows: list[str] = []
                used_tk = 0
                for idx, it in sub:
                    row_s = f"[idx={idx}] {json.dumps(it, ensure_ascii=False)}"
                    if estimate_tokens(row_s) > max_tokens - 100 and not picked_rows:
                        row_s = row_s[: max(400, int(max_tokens * 1.3))] + "...(单条超长已截断)"
                    rtk = estimate_tokens(row_s)
                    if picked_rows and used_tk + rtk > max_tokens - 80:
                        break
                    picked_rows.append(row_s)
                    used_tk += rtk
                next_off = offset + len(picked_rows)
                foot = (
                    f"\n\n[分页提示: 匹配共 {len(matched)} 条，本次展示第 {offset + 1}~{next_off} 条；继续请传 offset={next_off}]"
                    if next_off < len(matched)
                    else f"\n\n[已展示全部 {len(matched)} 条匹配结果]"
                )
                return f"{head_tag}\n条件: `{json_filter}`\n" + "\n".join(picked_rows) + foot

    # 2. 按行号精确读取模式
    if line_range:
        m = re.match(r"^\s*L?(\d+)(?:\s*[-~到]\s*L?(\d+))?\s*$", line_range, re.I)
        if not m:
            return f"line_range 格式无效: {line_range}，示例：'120-180' 或 '45'"
        a_ln = max(1, int(m.group(1)))
        b_ln = min(len(lines), max(a_ln, int(m.group(2) or a_ln)))
        if a_ln > len(lines):
            return f"{head_tag}\n指定起始行 L{a_ln} 超出总行数 ({len(lines)})。"
        picked: list[str] = []
        used_tk = 0
        last_ln = a_ln - 1
        for ln_no in range(a_ln, b_ln + 1):
            row = f"L{ln_no}: {lines[ln_no - 1]}"
            rtk = estimate_tokens(row)
            if picked and used_tk + rtk > max_tokens - 80:
                break
            if not picked and rtk > max_tokens - 80:
                row = row[: max(400, int(max_tokens * 1.3))] + "...(单行超长)"
                rtk = estimate_tokens(row)
            picked.append(row)
            used_tk += rtk
            last_ln = ln_no
        foot = (
            f"\n\n[分页提示: 已返回 L{a_ln}-L{last_ln}，剩余请传 line_range=\"{last_ln + 1}-{b_ln}\"]"
            if last_ln < b_ln
            else f"\n\n[已返回指定区间 L{a_ln}-L{last_ln}]"
        )
        return f"{head_tag}\n" + "\n".join(picked) + foot

    # 3. 按关键词命中及 ±10 行上下文切片
    if keyword:
        kw_low = keyword.lower()
        hits = [i for i, ln in enumerate(lines) if kw_low in ln.lower()]
        if not hits:
            return f"{head_tag}\n未在原文中检索到关键词「{keyword}」。"
        # 合并重叠窗口（0-based）
        windows: list[list[int]] = []
        for h in hits:
            lo, hi = max(0, h - 10), min(len(lines) - 1, h + 10)
            if windows and lo <= windows[-1][1] + 1:
                windows[-1][1] = max(windows[-1][1], hi)
            else:
                windows.append([lo, hi])
        sub_wins = windows[offset:]
        blocks: list[str] = []
        used_tk = 0
        shown_wins = 0
        for lo, hi in sub_wins:
            blk = "\n".join(f"L{k + 1}: {lines[k]}" for k in range(lo, hi + 1))
            btk = estimate_tokens(blk)
            if blocks and used_tk + btk > max_tokens - 80:
                break
            if not blocks and btk > max_tokens - 80:
                blk = blk[: max(400, int(max_tokens * 1.3))] + "..."
                btk = estimate_tokens(blk)
            blocks.append(f"--- [命中窗口 L{lo + 1}-L{hi + 1}] ---\n{blk}")
            used_tk += btk
            shown_wins += 1
        next_w = offset + shown_wins
        foot = (
            f"\n\n[分页提示: 关键词命中 {len(hits)} 处（{len(windows)} 个窗口），本次返回窗口 {offset + 1}~{next_w}；继续请传 offset={next_w}]"
            if next_w < len(windows)
            else f"\n\n[已展示全部 {len(windows)} 个命中窗口]"
        )
        return f"{head_tag}\n关键词: `{keyword}`\n" + "\n\n".join(blocks) + foot

    # 4. 字符偏移顺次翻页
    char_budget = max(500, int(max_tokens * 1.4))
    chunk = raw[offset : offset + char_budget]
    next_off = offset + len(chunk)
    foot = (
        f"\n\n[分片阅读: 当前字符 {offset}~{next_off}/{len(raw)}，继续向后翻页请传 offset={next_off}]"
        if next_off < len(raw)
        else "\n\n[已读完该暂存块全部内容]"
    )
    return f"{head_tag}\n{chunk}{foot}"


# ── ④ ReAct 步间「近清远淡」滑动衰减 & 终极熔断器 ──

def _make_step_stub(content: str, stub_max_tokens: int = 250) -> str:
    txt = str(content or "").strip()
    m_tool = re.match(r"工具「([^」]+)」的结果：\n([\s\S]*)", txt)
    tool_name = m_tool.group(1) if m_tool else "tool"
    body = m_tool.group(2) if m_tool else txt
    # 剥离尾部的 "继续你的决策。"
    body = re.sub(r"\n+继续你的决策。[\s\S]*$", "", body).strip()

    handle_m = re.search(r"句柄:\s*(D_[A-Z]+_\d+)", body) or re.search(r'buf_id="(D_[A-Z]+_\d+)"', body)
    handle_str = f" | 暂存句柄: {handle_m.group(1)}（如需核实可调 read_zone_d_buffer）" if handle_m else ""

    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    head_brief = lines[0][:140] if lines else body[:140]
    tail_brief = lines[-1][:100] if len(lines) > 1 else ""
    stub = (
        f"[已折叠前序工具结果 | 工具: {tool_name}{handle_str}]\n"
        f"摘要: {head_brief}" + (f" ... {tail_brief}" if tail_brief and tail_brief != head_brief else "") +
        "\n\n继续你的决策。"
    )
    if estimate_tokens(stub) > stub_max_tokens:
        cap = max(120, int(stub_max_tokens * 1.3))
        stub = stub[:cap] + "...\n\n继续你的决策。"
    return stub


def age_react_messages(
    messages: list[dict[str, Any]],
    zone_d_start_idx: int,
    *,
    stub_max_tokens: int = 250,
) -> tuple[list[dict[str, Any]], int]:
    """对 ReAct 循环中的历史工具观察执行步间滑动衰减：仅保留最新 1 步完整视图，更早步骤折为存根。"""
    if zone_d_start_idx < 0 or zone_d_start_idx >= len(messages) - 1:
        return [dict(m) for m in messages], 0

    tool_obs_indices = [
        i for i in range(zone_d_start_idx + 1, len(messages))
        if messages[i].get("role") == "user" and "工具「" in str(messages[i].get("content") or "")
    ]
    if len(tool_obs_indices) <= 1:
        return [dict(m) for m in messages], 0

    to_age = set(tool_obs_indices[:-1])
    aged_out: list[dict[str, Any]] = []
    aged_count = 0
    for idx, msg in enumerate(messages):
        item = dict(msg)
        if idx in to_age:
            orig = str(item.get("content") or "")
            if estimate_tokens(orig) > stub_max_tokens:
                item["content"] = _make_step_stub(orig, stub_max_tokens=stub_max_tokens)
                aged_count += 1
        aged_out.append(item)
    return aged_out, aged_count


def enforce_pre_gateway_circuit_breaker(
    system: str,
    messages: list[dict[str, Any]],
    zone_d_start_idx: int,
    *,
    model: str = "",
    cfg: dict | None = None,
) -> tuple[str, list[dict[str, Any]], int]:
    """请求前终极熔断器：防止极端情况下溢出模型输入上限。返回 (system, messages, level)。"""
    ncfg = normalize_config(cfg)
    win, out_res = resolve_context_window(model, ncfg)
    safety = max(500, int(ncfg.get("zone_d_safety_margin_tokens") or 2000))
    limit = max(2048, win - out_res - safety)

    out_msgs = [dict(m) for m in messages]

    def _total() -> int:
        return estimate_tokens(system) + sum(estimate_tokens(str(m.get("content") or "")) for m in out_msgs)

    if _total() <= limit:
        return system, out_msgs, 0

    level = 1
    # Level 1: 压缩最新工具观察至 50%
    for i in range(len(out_msgs) - 1, max(0, zone_d_start_idx), -1):
        if out_msgs[i].get("role") == "user":
            c = str(out_msgs[i].get("content") or "")
            if estimate_tokens(c) > 800:
                half = max(350, len(c) // 4)
                out_msgs[i]["content"] = c[:half] + "\n... [终极熔断一级收紧，详见内存句柄] ...\n" + c[-half:]
        if _total() <= limit:
            return system, out_msgs, level

    # Level 2: 压缩 Zone D 初始用户输入 / RAG 块
    level = 2
    if 0 <= zone_d_start_idx < len(out_msgs):
        c = str(out_msgs[zone_d_start_idx].get("content") or "")
        if estimate_tokens(c) > 1000:
            excess_chars = max(400, int((_total() - limit) * 1.4))
            keep_len = max(600, len(c) - excess_chars)
            half = max(300, keep_len // 2)
            out_msgs[zone_d_start_idx]["content"] = (
                c[:half] + "\n... [终极熔断二级收紧，原文完整见 D_USER_0] ...\n" + c[-half:]
            )
        if _total() <= limit:
            return system, out_msgs, level

    # Level 3: 临时从头部裁剪当次请求视图中的 Zone C 最早热轮次（不修改持久化存储）
    level = 3
    trimmed_c = 0
    while _total() > limit and trimmed_c < max(0, zone_d_start_idx):
        if len(out_msgs) <= 1:
            break
        out_msgs.pop(0)
        trimmed_c += 1

    return system, out_msgs, level


# ── 四区上下文实时计量快照构建器 ──

def build_context_usage_snapshot(
    *,
    model: str = "",
    cfg: dict | None = None,
    zone_a_parts: dict[str, int] | None = None,
    zone_b_tokens: int = 0,
    zone_b_meta: dict[str, Any] | None = None,
    zone_c_messages: list[dict[str, Any]] | None = None,
    zone_d_user_tokens: int = 0,
    zone_d_rag_tokens: int = 0,
    zone_d_tool_tokens: int = 0,
    zone_d_react_decision_tokens: int = 0,
    raw_user_tokens: int = 0,
    raw_rag_tokens: int = 0,
    raw_tool_tokens: int = 0,
    pad: ZoneDScratchpad | None = None,
    plugin_active: bool = False,
    stm_active: bool = False,
    aged_steps_count: int = 0,
    circuit_breaker_level: int = 0,
) -> dict[str, Any]:
    ncfg = normalize_config(cfg)
    a_parts = {k: max(0, int(v)) for k, v in (zone_a_parts or {}).items()}
    tokens_a = sum(a_parts.values())
    tokens_b = max(0, int(zone_b_tokens))
    c_msgs = zone_c_messages or []
    tokens_c = sum(estimate_tokens(str(m.get("content") or "")) for m in c_msgs)

    tokens_d = (
        max(0, int(zone_d_user_tokens))
        + max(0, int(zone_d_rag_tokens))
        + max(0, int(zone_d_tool_tokens))
        + max(0, int(zone_d_react_decision_tokens))
    )
    raw_d = (
        max(int(raw_user_tokens or 0), int(zone_d_user_tokens))
        + max(int(raw_rag_tokens or 0), int(zone_d_rag_tokens))
        + max(int(raw_tool_tokens or 0), int(zone_d_tool_tokens))
        + max(0, int(zone_d_react_decision_tokens))
    )

    budget_info = compute_zone_d_budget(tokens_a, tokens_b, tokens_c, ncfg, model=model)
    total_tokens = tokens_a + tokens_b + tokens_c + tokens_d
    input_limit = int(budget_info["input_limit"])
    win = int(budget_info["context_window"])
    kv_prefix = tokens_a + tokens_b + tokens_c

    spilled = pad.spilled_summaries() if pad is not None else []
    saved_total = max(0, raw_d - tokens_d)
    for sp in spilled:
        saved_total = max(saved_total, sum(int(x.get("saved_tokens") or 0) for x in spilled))
    raw_d_eff = max(raw_d, tokens_d + saved_total)
    saved_pct = round((saved_total / raw_d_eff) * 100, 1) if saved_total > 0 and raw_d_eff > 0 else 0.0

    def _pct(val: int, denom: int) -> float:
        return round((val / denom) * 100, 1) if denom > 0 else 0.0

    bm = zone_b_meta or {}
    return {
        "model": model or "default",
        "context_window": win,
        "max_output_reserve": int(budget_info["max_output_reserve"]),
        "safety_margin": int(budget_info["safety_margin"]),
        "input_limit": input_limit,
        "total_tokens": total_tokens,
        "utilization_pct": _pct(total_tokens, input_limit),
        "window_utilization_pct": _pct(total_tokens, win),
        "kv_cache_prefix_tokens": kv_prefix,
        "kv_cache_prefix_pct": _pct(kv_prefix, total_tokens),
        "plugin_active": bool(plugin_active),
        "stm_active": bool(stm_active),
        "compressed_any": bool(spilled) or saved_total > 0,
        "saved_tokens_total": saved_total,
        "saved_pct_total": saved_pct,
        "raw_zone_d_tokens": raw_d_eff,
        "circuit_breaker_level": int(circuit_breaker_level),
        "zones": {
            "A": {
                "label": "Zone A · 静态系统前缀",
                "tokens": tokens_a,
                "pct_of_total": _pct(tokens_a, total_tokens),
                "cacheable": True,
                "breakdown": a_parts,
            },
            "B": {
                "label": "Zone B · 短期记忆目录",
                "tokens": tokens_b,
                "cap_tokens": 3000,
                "pct_of_total": _pct(tokens_b, total_tokens),
                "topics_count": int(bm.get("topics_count") or 0),
                "archived_watermark_seq": int(bm.get("archived_watermark_seq") or 0),
                "active": bool(tokens_b > 0 or stm_active),
            },
            "C": {
                "label": "Zone C · 近期活动热窗口",
                "tokens": tokens_c,
                "low_watermark": 8000,
                "high_watermark": 24000,
                "pct_of_total": _pct(tokens_c, total_tokens),
                "messages_count": len(c_msgs),
                "turns_count": max(0, len(c_msgs) // 2),
            },
            "D": {
                "label": "Zone D · 当轮动态挂载区",
                "tokens": tokens_d,
                "raw_tokens": raw_d_eff,
                "budget_tokens": int(budget_info["budget_d"]),
                "pct_of_total": _pct(tokens_d, total_tokens),
                "budget_pct": _pct(tokens_d, int(budget_info["budget_d"])),
                "saved_tokens": saved_total,
                "saved_pct": saved_pct,
                "breakdown": {
                    "user_input": max(0, int(zone_d_user_tokens)),
                    "rag_context": max(0, int(zone_d_rag_tokens)),
                    "tool_observations": max(0, int(zone_d_tool_tokens)),
                    "react_decisions": max(0, int(zone_d_react_decision_tokens)),
                },
                "spilled_buffers": spilled,
                "aged_steps_count": int(aged_steps_count or (pad.aged_steps_count if pad else 0)),
                "buffer_reads_count": int(pad.buffer_reads_count if pad else 0),
            },
        },
    }
