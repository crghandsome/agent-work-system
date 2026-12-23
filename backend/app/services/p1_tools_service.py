"""P1 复杂长任务与多 Agent 协作工具实现：
1. plan_manage：会话级结构化任务规划与进度板（落盘 outputs/_plans/，透传 [PLAN_UPDATE] 给前端渲染进度条）
2. ask_user：通用人机追问与高危审批挂起（返回 [ASK_USER_SUSPEND] 立即暂停本轮循环并弹出可点击选项卡片）
3. a2a_delegate_parallel：多子 Agent 并行扇出委托（独立 DB Session 线程池执行，共享 trace_id 与事件流，聚合交付文件）
4. a2a_delegate_peer：外部 A2A Peer 白名单出站调用（复用 a2a_service.run_outbound_task）
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from .artifact_files import ensure_outputs

_PLAN_LOCK = threading.RLock()
_VALID_STEP_STATUSES = {"pending", "in_progress", "done", "failed", "skipped"}

PLAN_MARKER = "[PLAN_UPDATE]"
ASK_USER_MARKER = "[ASK_USER_SUSPEND]"


# ── 1. plan_manage（长任务进度板）────────────────────────────────────────────

def _plans_dir() -> Path:
    d = ensure_outputs() / "_plans"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _plan_file(session_key: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", (session_key or "default").strip())[:96] or "default"
    return _plans_dir() / f"{safe}.json"


def _load_plan(session_key: str) -> dict[str, Any]:
    fp = _plan_file(session_key)
    if not fp.is_file():
        return {"title": "", "steps": [], "updated_at": ""}
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("steps"), list):
            return data
    except Exception:
        pass
    return {"title": "", "steps": [], "updated_at": ""}


def _save_plan(session_key: str, data: dict[str, Any]) -> None:
    fp = _plan_file(session_key)
    tmp = fp.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(fp)


def _format_plan_output(plan: dict[str, Any]) -> str:
    steps = plan.get("steps") or []
    title = plan.get("title") or "任务执行计划"
    done_cnt = sum(1 for s in steps if s.get("status") == "done")
    total = len(steps)
    icon_map = {
        "done": "[x]",
        "in_progress": "[~]",
        "failed": "[!]",
        "skipped": "[-]",
        "pending": "[ ]",
    }
    lines = [f"[plan_manage] {title}（进度 {done_cnt}/{total}）"]
    for s in steps:
        ic = icon_map.get(s.get("status", "pending"), "[ ]")
        note = f" —— {s['note']}" if s.get("note") else ""
        lines.append(f"  {ic} ({s.get('id', '')}) {s.get('title', '')}{note}")
    payload = {"title": title, "done": done_cnt, "total": total, "steps": steps}
    lines.append(f"{PLAN_MARKER} {json.dumps(payload, ensure_ascii=False)}")
    return "\n".join(lines)


def plan_manage(
    action: str = "get",
    *,
    title: str = "",
    steps: list[dict[str, Any]] | None = None,
    step_id: str = "",
    status: str = "",
    note: str = "",
    session_key: str = "default",
) -> str:
    act = (action or "get").strip().lower()
    now_iso = datetime.now(timezone.utc).isoformat()

    with _PLAN_LOCK:
        cur = _load_plan(session_key)

        if act == "get":
            if not cur.get("steps"):
                return "[plan_manage] 当前会话暂无任务计划。"
            return _format_plan_output(cur)

        if act == "clear":
            empty = {"title": "", "steps": [], "updated_at": now_iso}
            _save_plan(session_key, empty)
            return f"[plan_manage] 已清空当前会话任务计划。\n{PLAN_MARKER} {json.dumps({'title': '', 'done': 0, 'total': 0, 'steps': []}, ensure_ascii=False)}"

        if act == "set":
            raw_steps = steps if isinstance(steps, list) else []
            if not raw_steps:
                return "[plan_manage] action='set' 时必须提供非空的 steps 列表。"
            norm_steps: list[dict[str, str]] = []
            for idx, item in enumerate(raw_steps[:20], 1):
                if isinstance(item, str):
                    st_title = item.strip()
                    st_id = str(idx)
                    st_status = "pending"
                    st_note = ""
                elif isinstance(item, dict):
                    st_title = str(item.get("title") or item.get("text") or "").strip()
                    st_id = str(item.get("id") or idx).strip()
                    st_status = str(item.get("status") or "pending").strip().lower()
                    if st_status not in _VALID_STEP_STATUSES:
                        st_status = "pending"
                    st_note = str(item.get("note") or "").strip()[:200]
                else:
                    continue
                if st_title:
                    norm_steps.append({
                        "id": st_id,
                        "title": st_title[:120],
                        "status": st_status,
                        "note": st_note,
                    })
            if not norm_steps:
                return "[plan_manage] steps 中没有有效的步骤标题。"
            cur = {
                "title": (title or cur.get("title") or "任务执行计划").strip()[:80],
                "steps": norm_steps,
                "updated_at": now_iso,
            }
            _save_plan(session_key, cur)
            return _format_plan_output(cur)

        if act == "update":
            if not cur.get("steps"):
                return "[plan_manage] 当前没有可更新的计划，请先调用 action='set' 创建计划。"
            target_id = str(step_id or "").strip()
            new_status = (status or "").strip().lower()
            if new_status and new_status not in _VALID_STEP_STATUSES:
                return f"[plan_manage] 无效状态 '{new_status}'，可选: {sorted(_VALID_STEP_STATUSES)}"
            matched = None
            for s in cur["steps"]:
                if target_id and (str(s.get("id")) == target_id or s.get("title") == target_id):
                    matched = s
                    break
            if matched is None:
                return f"[plan_manage] 未找到步骤 '{target_id}'。现有步骤: {[s['id'] + ':' + s['title'] for s in cur['steps']]}"
            if new_status:
                matched["status"] = new_status
            if note is not None and str(note).strip():
                matched["note"] = str(note).strip()[:200]
            if title and title.strip():
                cur["title"] = title.strip()[:80]
            cur["updated_at"] = now_iso
            _save_plan(session_key, cur)
            return _format_plan_output(cur)

        return f"[plan_manage] 未知 action: {act}（支持 set / update / get / clear）"


def extract_plan_event(text: str) -> dict[str, Any] | None:
    if PLAN_MARKER not in (text or ""):
        return None
    for line in reversed((text or "").splitlines()):
        if line.startswith(PLAN_MARKER):
            raw = line[len(PLAN_MARKER):].strip()
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    return None


# ── 2. ask_user（回合内静默阻塞挂起 + 前端静默回传唤醒）─────────────────────

_ASK_LOCK = threading.RLock()
_PENDING_ASKS: dict[str, dict[str, Any]] = {}


def resolve_ask_user(ask_id: str, *, answer: str = "", canceled: bool = False) -> dict[str, Any]:
    """前端用户点击选项或提交自定义回复后调用，静默唤醒挂起中的 ask_user 线程。"""
    key = (ask_id or "").strip()
    with _ASK_LOCK:
        entry = _PENDING_ASKS.get(key)
        if not entry:
            return {"ok": False, "error": "该确认请求已过期或已完成", "ask_id": key}
        entry["answer"] = (answer or "").strip()
        entry["canceled"] = bool(canceled)
        entry["event"].set()
        return {"ok": True, "ask_id": key, "canceled": bool(canceled)}


def get_pending_asks(session_key: str = "") -> list[dict[str, Any]]:
    """查询当前处于静默等待中的确认卡片（供重连兜底）。"""
    sk = (session_key or "").strip()
    with _ASK_LOCK:
        out = []
        for entry in _PENDING_ASKS.values():
            if sk and entry.get("session_key") != sk:
                continue
            out.append({"ask_id": entry["ask_id"], **entry["payload"]})
        return out


def ask_user(
    question: str,
    *,
    options: list[str] | None = None,
    kind: str = "clarify",
    context: str = "",
    allow_custom: bool = True,
    wait_timeout: int = 600,
) -> str:
    from . import tool_registry

    q = (question or "").strip()
    if not q:
        return "question 不能为空。"
    k = (kind or "clarify").strip().lower()
    if k not in ("clarify", "approval"):
        k = "clarify"
    clean_opts = [str(o).strip()[:80] for o in (options or []) if str(o).strip()][:8]
    if k == "approval" and not clean_opts:
        clean_opts = ["确认执行", "取消"]
    payload = {
        "question": q[:500],
        "kind": k,
        "options": clean_opts,
        "context": (context or "").strip()[:600],
        "allow_custom": bool(allow_custom),
    }

    emitter = tool_registry.get_active_event_emitter()
    if not callable(emitter):
        # 无实时流上下文（如单测直接调用）：退回非阻塞标记
        return f"{ASK_USER_MARKER} {json.dumps(payload, ensure_ascii=False)}"

    ask_id = f"ask_{uuid.uuid4().hex[:10]}"
    ev = threading.Event()
    sk = tool_registry.get_active_session_key()
    cancel_ev = tool_registry.get_active_cancel_event()
    entry = {
        "ask_id": ask_id,
        "session_key": sk,
        "event": ev,
        "answer": "",
        "canceled": False,
        "payload": payload,
        "created_at": time.monotonic(),
    }
    with _ASK_LOCK:
        _PENDING_ASKS[ask_id] = entry

    try:
        emitter({"type": "ask_user", "ask_id": ask_id, **payload})
    except Exception:
        pass

    deadline = time.monotonic() + max(10, min(1800, int(wait_timeout or 600)))
    try:
        while not ev.is_set():
            if cancel_ev is not None and getattr(cancel_ev, "is_set", lambda: False)():
                entry["canceled"] = True
                break
            if time.monotonic() >= deadline:
                break
            ev.wait(timeout=0.3)
    finally:
        with _ASK_LOCK:
            _PENDING_ASKS.pop(ask_id, None)
        try:
            emitter({"type": "ask_user_resolved", "ask_id": ask_id})
        except Exception:
            pass

    if entry.get("canceled"):
        return "[ask_user] 用户已取消本次确认。"
    ans = (entry.get("answer") or "").strip()
    if not ans:
        return "[ask_user] 等待用户回复超时，未收到确认。请简短告知用户并结束本轮。"
    return (
        f"[ask_user] 用户已静默确认并选择：{ans}\n"
        "请直接按照用户的这一指令继续执行后续步骤，不要重复询问。"
    )


def extract_ask_user_event(text: str) -> dict[str, Any] | None:
    if ASK_USER_MARKER not in (text or ""):
        return None
    for line in (text or "").splitlines():
        if line.startswith(ASK_USER_MARKER):
            raw = line[len(ASK_USER_MARKER):].strip()
            try:
                data = json.loads(raw)
                if isinstance(data, dict) and data.get("question"):
                    return data
            except Exception:
                pass
    return None


def format_ask_user_reply(payload: dict[str, Any]) -> str:
    """将 ask_user 负载格式化为既可持久化存储、又能被前端自动识别为交互卡片的正文。"""
    return f"{ASK_USER_MARKER} {json.dumps(payload, ensure_ascii=False)}"


# ── 3. a2a_delegate_parallel（并行扇出委托）──────────────────────────────────

def a2a_delegate_parallel(
    db: Session,
    agent,
    tasks: list[dict[str, Any]],
    *,
    max_workers: int = 4,
) -> str:
    from ..db import get_session_factory
    from . import a2a_service

    if not isinstance(tasks, list) or not tasks:
        return "tasks 必须是非空数组，每项包含 agent_name 和 message。"
    if len(tasks) > 8:
        return "单次并行委托最多支持 8 个子任务。"

    caller_name = getattr(agent, "name", "") if agent is not None else ""
    caller_id = getattr(agent, "id", "orch") if agent is not None else "orch"
    ctx = a2a_service.get_active_a2a_context()
    trace_id = ctx.get("trace_id") or a2a_service.new_trace_id()
    parent_task_id = ctx.get("parent_task_id") or ""
    on_event = ctx.get("on_event")
    model = ctx.get("model") or ""
    next_depth = int(ctx.get("depth") or 0) + (1 if parent_task_id else 0)

    normalized: list[tuple[int, str, str]] = []
    for idx, item in enumerate(tasks):
        if not isinstance(item, dict):
            return f"第 {idx + 1} 个任务格式错误，必须为对象 {{agent_name, message}}。"
        aname = str(item.get("agent_name") or "").strip()
        msg = str(item.get("message") or "").strip()
        if not aname or not msg:
            return f"第 {idx + 1} 个任务缺少 agent_name 或 message。"
        if caller_name and aname == caller_name:
            return f"不能将任务委托给自己（{caller_name}）。"
        normalized.append((idx, aname, msg))

    def _run_one(idx: int, aname: str, msg: str) -> dict[str, Any]:
        started = time.monotonic()
        worker_db = get_session_factory()()
        try:
            task, created = a2a_service.get_or_create_task(
                worker_db,
                idempotency_key=f"p-tool:{caller_id}:{aname}:{uuid.uuid4().hex[:10]}",
                direction="internal",
                agent_name=aname,
                trace_id=trace_id,
                parent_task_id=parent_task_id,
                depth=next_depth,
                message=msg,
            )
            if created and task.state == "submitted":
                task = a2a_service.run_internal_task(worker_db, task, on_event=on_event, model=model)
            worker_db.commit()
            return {
                "index": idx,
                "agent_name": aname,
                "state": task.state,
                "result": task.result or task.error or "",
                "files": list(task.files or []),
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        except Exception as exc:
            worker_db.rollback()
            return {
                "index": idx,
                "agent_name": aname,
                "state": "failed",
                "result": f"{type(exc).__name__}: {exc}",
                "files": [],
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        finally:
            worker_db.close()

    workers = max(1, min(5, int(max_workers or 4), len(normalized)))
    results_by_idx: dict[int, dict[str, Any]] = {}
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_run_one, idx, aname, msg): idx for idx, aname, msg in normalized}
        for fut in as_completed(futs):
            res = fut.result()
            results_by_idx[res["index"]] = res

    total_ms = int((time.monotonic() - t0) * 1000)
    lines = [f"[a2a_delegate_parallel] 共 {len(normalized)} 个子任务并行完成（总耗时 {total_ms}ms，trace={trace_id[:12]}）"]
    all_files: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for idx in range(len(normalized)):
        r = results_by_idx[idx]
        lines.append(f"\n### [{idx + 1}] {r['agent_name']} ({r['state']}, {r['duration_ms']}ms)\n{r['result']}")
        for f in r["files"]:
            u = f.get("download_url") or f.get("url") or ""
            if u and u not in seen_urls:
                seen_urls.add(u)
                all_files.append(f)

    if all_files:
        lines.append(
            "\n" + "\n".join(
                f"[交付文件] {f['name']}|{f.get('download_url') or f.get('url')}|{f.get('size', 0)}"
                for f in all_files
            )
        )
    return "\n".join(lines)


# ── 4. a2a_delegate_peer（外部 A2A Peer 白名单调用）──────────────────────────

def a2a_delegate_peer(db: Session, agent, peer_name: str, message: str) -> str:
    from ..models import A2APeer
    from . import a2a_service

    clean_peer = (peer_name or "").strip()
    if not clean_peer or clean_peer.lower() == "list":
        peers = db.query(A2APeer).filter(A2APeer.enabled.is_(True)).order_by(A2APeer.name.asc()).all()
        if not peers:
            return "当前暂无已启用的外部 A2A Peer。"
        return "【已启用的外部 A2A Peer】\n" + "\n".join(
            f"- {p.name} ({p.id}): {p.description or p.base_url}" for p in peers
        )

    peer = (
        db.query(A2APeer)
        .filter((A2APeer.name == clean_peer) | (A2APeer.id == clean_peer))
        .first()
    )
    if peer is None:
        return f"[failed] 外部 A2A Peer '{clean_peer}' 未登记（可先传 peer_name='list' 查看白名单）"
    if not peer.enabled:
        return f"[failed] 外部 A2A Peer '{peer.name}' 已被禁用，拒绝出站调用"

    msg = (message or "").strip()
    if not msg:
        return "[failed] message 不能为空。"

    ctx = a2a_service.get_active_a2a_context()
    trace_id = ctx.get("trace_id") or a2a_service.new_trace_id()
    parent_task_id = ctx.get("parent_task_id") or ""
    caller_id = getattr(agent, "id", "orch") if agent is not None else "orch"

    task, created = a2a_service.get_or_create_task(
        db,
        idempotency_key=f"peer:{caller_id}:{peer.id}:{uuid.uuid4().hex[:10]}",
        direction="outbound",
        peer_name=peer.name,
        trace_id=trace_id,
        parent_task_id=parent_task_id,
        message=msg,
    )
    if created and task.state == "submitted":
        task = a2a_service.run_outbound_task(db, task, peer)
        db.commit()
    return f"[{task.state}] (peer={peer.name}) {task.result or task.error or ''}"
