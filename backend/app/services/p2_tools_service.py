"""P2 主动运行与企业业务闭环工具实现：
1. schedule_task：定时/周期 Cron 与一次性延迟任务（落盘 outputs/_schedules/tasks.json + 后台守护线程）
2. send_notification：多渠道消息推送（站内 inbox / 企微·钉钉·飞书 Webhook / SMTP 邮件，自动脱敏与白名单约束）
3. sql_query：受控只读 SQL 查询（Schema 自省 + 严禁写操作 + 强制 LIMIT + 支持导出 CSV 联动沙箱，内置演示项目台账 SQLite）
4. browser_action：SSRF 防护网页 DOM 结构化提取（标题/正文/链接/表格/表单，预留外部 Playwright CDP 截图扩展）
5. vision_ocr：上传图片多模态理解与 OCR（读取 outputs/ 图片，调用视觉模型解析文字/表格/画面）
"""
from __future__ import annotations

import base64
import csv
import io
import json
import os
import re
import secrets
import smtplib
import sqlite3
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx

from . import p0_tools_service
from .artifact_files import ensure_outputs, run_output_dir
from .audit_service import audit

_SCHED_LOCK = threading.RLock()
_NOTIFY_LOCK = threading.RLock()
_SQL_LOCK = threading.RLock()
_SCHED_THREAD_STARTED = False
_SCHED_STOP = threading.Event()
_RUNNING_SCHED_IDS: set[str] = set()

_MAX_SCHEDULES = 50
_MAX_SQL_ROWS = 200
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


# ── 公共工具：隐私脱敏 ────────────────────────────────────────────────────────

def _redact_sensitive(text: str) -> str:
    s = str(text or "")
    s = re.sub(r"(?<!\d)1[3-9]\d{9}(?!\d)", "[手机号已脱敏]", s)
    s = re.sub(r"\b\d{17}[\dXx]\b", "[身份证号已脱敏]", s)
    s = re.sub(r"\b(sk-|tvly-)[A-Za-z0-9._-]{12,}\b", "[密钥已脱敏]", s)
    return s


# ── 1. schedule_task（定时与周期触发任务）────────────────────────────────────

def _sched_file() -> Path:
    d = ensure_outputs() / "_schedules"
    d.mkdir(parents=True, exist_ok=True)
    return d / "tasks.json"


def _load_schedules() -> list[dict[str, Any]]:
    fp = _sched_file()
    if not fp.is_file():
        return []
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_schedules(items: list[dict[str, Any]]) -> None:
    fp = _sched_file()
    tmp = fp.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(fp)


def _cron_field_match(expr: str, value: int, min_v: int, max_v: int) -> bool:
    for part in expr.split(","):
        part = part.strip()
        if not part:
            continue
        if part == "*":
            return True
        if part.startswith("*/"):
            step = int(part[2:])
            if step > 0 and (value - min_v) % step == 0:
                return True
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            if int(lo_s) <= value <= int(hi_s):
                return True
            continue
        if int(part) == value:
            return True
    return False


def _validate_cron(cron_expr: str) -> tuple[bool, str]:
    parts = (cron_expr or "").strip().split()
    if len(parts) != 5:
        return False, "cron 必须是标准 5 段格式（分 时 日 月 周），例如 '0 17 * * 5'"
    bounds = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
    try:
        for p, (lo, hi) in zip(parts, bounds):
            _cron_field_match(p, lo, lo, hi)
    except Exception as exc:
        return False, f"cron 表达式语法错误: {exc}"
    return True, ""


def _cron_matches_now(cron_expr: str, dt: datetime) -> bool:
    parts = cron_expr.strip().split()
    if len(parts) != 5:
        return False
    # Python weekday: Mon=0..Sun=6 -> cron: Sun=0/7, Mon=1..Sat=6
    cron_dow = (dt.weekday() + 1) % 7
    dow_ok = _cron_field_match(parts[4], cron_dow, 0, 7) or (
        cron_dow == 0 and _cron_field_match(parts[4], 7, 0, 7)
    )
    return (
        _cron_field_match(parts[0], dt.minute, 0, 59)
        and _cron_field_match(parts[1], dt.hour, 0, 23)
        and _cron_field_match(parts[2], dt.day, 1, 31)
        and _cron_field_match(parts[3], dt.month, 1, 12)
        and dow_ok
    )


def _execute_scheduled_item(task_id: str) -> dict[str, Any]:
    from ..db import get_session_factory
    from . import a2a_service, orchestrator_service

    with _SCHED_LOCK:
        if task_id in _RUNNING_SCHED_IDS:
            return {"ok": False, "error": "任务正在执行中，已跳过重入"}
        items = _load_schedules()
        item = next((x for x in items if x["id"] == task_id), None)
        if not item:
            return {"ok": False, "error": "任务不存在"}
        _RUNNING_SCHED_IDS.add(task_id)

    started_iso = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    status = "succeeded"
    result_text = ""
    db = get_session_factory()()
    try:
        target_agent = (item.get("agent_name") or "").strip()
        prompt = item.get("prompt") or ""
        if target_agent and target_agent != "orchestrator":
            t, created = a2a_service.get_or_create_task(
                db,
                idempotency_key=f"sched:{task_id}:{int(time.time())}",
                direction="internal",
                agent_name=target_agent,
                message=prompt,
            )
            if created and t.state == "submitted":
                t = a2a_service.run_internal_task(db, t)
            status = "succeeded" if t.state == "completed" else "failed"
            result_text = t.result or t.error or ""
        else:
            sess = orchestrator_service.start_session(db)
            out = orchestrator_service.chat(db, sess, prompt)
            result_text = str(out.get("reply") or "")
        db.commit()

        # 可选自动通知
        notify_ch = (item.get("notify_channel") or "").strip()
        if notify_ch:
            send_notification(
                db,
                None,
                action="send",
                channel=notify_ch,
                title=f"[定时任务] {item.get('name', task_id)}",
                content=result_text[:2000],
            )
    except Exception as exc:
        status = "failed"
        result_text = f"{type(exc).__name__}: {exc}"
    finally:
        db.close()
        with _SCHED_LOCK:
            _RUNNING_SCHED_IDS.discard(task_id)
            items = _load_schedules()
            for x in items:
                if x["id"] == task_id:
                    x["last_run_at"] = started_iso
                    x["last_status"] = status
                    x["last_result"] = result_text[:600]
                    x["run_count"] = int(x.get("run_count") or 0) + 1
                    if x.get("kind") == "once":
                        x["enabled"] = False
                    break
            _save_schedules(items)
    return {"ok": status == "succeeded", "status": status, "result": result_text[:800]}


def _scheduler_loop() -> None:
    tz = timezone(timedelta(hours=8))
    while not _SCHED_STOP.is_set():
        try:
            now = datetime.now(tz)
            minute_key = now.strftime("%Y-%m-%d %H:%M")
            to_run: list[str] = []
            with _SCHED_LOCK:
                items = _load_schedules()
                changed = False
                for it in items:
                    if not it.get("enabled"):
                        continue
                    if it.get("kind") == "once":
                        run_at_s = it.get("run_at") or ""
                        try:
                            run_at_dt = datetime.fromisoformat(run_at_s)
                            if run_at_dt.tzinfo is None:
                                run_at_dt = run_at_dt.replace(tzinfo=tz)
                            if now >= run_at_dt:
                                it["enabled"] = False
                                changed = True
                                to_run.append(it["id"])
                        except Exception:
                            pass
                    elif it.get("kind") == "cron":
                        if it.get("last_minute_key") == minute_key:
                            continue
                        if _cron_matches_now(it.get("cron") or "", now):
                            it["last_minute_key"] = minute_key
                            changed = True
                            to_run.append(it["id"])
                if changed:
                    _save_schedules(items)
            for tid in to_run:
                threading.Thread(target=_execute_scheduled_item, args=(tid,), daemon=True).start()
        except Exception:
            pass
        _SCHED_STOP.wait(15.0)


def start_scheduler_daemon() -> None:
    global _SCHED_THREAD_STARTED
    with _SCHED_LOCK:
        if _SCHED_THREAD_STARTED:
            return
        _SCHED_THREAD_STARTED = True
        _SCHED_STOP.clear()
        t = threading.Thread(target=_scheduler_loop, name="aws-schedule-daemon", daemon=True)
        t.start()


def schedule_task(
    db,
    agent,
    action: str = "list",
    *,
    name: str = "",
    prompt: str = "",
    cron: str = "",
    delay_seconds: int = 0,
    run_at: str = "",
    agent_name: str = "orchestrator",
    notify_channel: str = "",
    task_id: str = "",
    enabled: bool | None = None,
) -> str:
    act = (action or "list").strip().lower()
    tz = timezone(timedelta(hours=8))

    if act == "list":
        with _SCHED_LOCK:
            items = _load_schedules()
        if not items:
            return "当前暂无定时/周期任务。"
        lines = [f"【定时任务列表（共 {len(items)} 项）】"]
        for it in items:
            st = "启用" if it.get("enabled") else "停用"
            trig = f"cron={it.get('cron')}" if it.get("kind") == "cron" else f"once@{it.get('run_at')}"
            last = f" | 上次: {it.get('last_run_at') or '未运行'} ({it.get('last_status') or '-'})"
            lines.append(f"- [{it['id']}] {it['name']}（{st}，{trig}，目标={it.get('agent_name','orchestrator')}，已执行 {it.get('run_count',0)} 次）{last}")
        return "\n".join(lines)

    if act == "create":
        if not (name or "").strip() or not (prompt or "").strip():
            return "创建定时任务必须提供 name 和 prompt。"
        with _SCHED_LOCK:
            items = _load_schedules()
            if len(items) >= _MAX_SCHEDULES:
                return f"定时任务数量已达上限（{_MAX_SCHEDULES}），请先清理旧任务。"
            if (cron or "").strip():
                ok, err = _validate_cron(cron)
                if not ok:
                    return err
                kind = "cron"
                eff_run_at = ""
            else:
                kind = "once"
                if (run_at or "").strip():
                    eff_run_at = run_at.strip()
                else:
                    sec = max(5, int(delay_seconds or 60))
                    eff_run_at = (datetime.now(tz) + timedelta(seconds=sec)).isoformat(timespec="seconds")
            tid = f"sched_{secrets.token_hex(4)}"
            entry = {
                "id": tid,
                "name": name.strip()[:80],
                "prompt": prompt.strip()[:2000],
                "kind": kind,
                "cron": (cron or "").strip(),
                "run_at": eff_run_at,
                "agent_name": (agent_name or "orchestrator").strip() or "orchestrator",
                "notify_channel": (notify_channel or "").strip(),
                "enabled": True,
                "run_count": 0,
                "last_run_at": "",
                "last_status": "",
                "last_result": "",
                "created_at": datetime.now(tz).isoformat(timespec="seconds"),
            }
            items.append(entry)
            _save_schedules(items)
        if db is not None:
            try:
                audit(db, actor=getattr(agent, "name", None) or "orchestrator", action="schedule_create", resource=tid, detail={"name": entry["name"], "kind": kind})
                db.commit()
            except Exception:
                pass
        return f"[schedule_task] 已创建定时任务 {tid}（{entry['name']}，触发方式: {entry['cron'] or entry['run_at']}，目标: {entry['agent_name']}）。"

    if act == "toggle":
        tid = (task_id or "").strip()
        with _SCHED_LOCK:
            items = _load_schedules()
            it = next((x for x in items if x["id"] == tid), None)
            if not it:
                return f"定时任务不存在: {tid}"
            it["enabled"] = (not it["enabled"]) if enabled is None else bool(enabled)
            _save_schedules(items)
            new_st = "启用" if it["enabled"] else "停用"
        return f"[schedule_task] 任务 {tid}（{it['name']}）已切换为：{new_st}。"

    if act == "delete":
        tid = (task_id or "").strip()
        with _SCHED_LOCK:
            items = _load_schedules()
            before = len(items)
            items = [x for x in items if x["id"] != tid]
            if len(items) == before:
                return f"定时任务不存在: {tid}"
            _save_schedules(items)
        return f"[schedule_task] 已删除定时任务 {tid}。"

    if act == "run_now":
        tid = (task_id or "").strip()
        res = _execute_scheduled_item(tid)
        return f"[schedule_task] 立即执行 {tid} -> ok={res.get('ok')} ({res.get('status')})\n{res.get('result') or res.get('error') or ''}"

    return f"未知 action: {act}（支持 list / create / toggle / run_now / delete）"


# ── 2. send_notification（多渠道消息触达 + 自动脱敏）──────────────────────────

def _notify_dir() -> Path:
    d = ensure_outputs() / "_notifications"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_channels() -> dict[str, dict[str, Any]]:
    channels: dict[str, dict[str, Any]] = {
        "in_app": {"name": "in_app", "type": "in_app", "description": "平台站内通知中心（默认可用，落盘 outputs/_notifications/inbox.json）"},
    }
    env_wh = (os.environ.get("AWS_WEBHOOK_URL") or "").strip()
    if env_wh:
        channels["default_webhook"] = {"name": "default_webhook", "type": "webhook", "url": env_wh, "description": "环境变量配置的默认 Webhook"}
    if (os.environ.get("AWS_SMTP_HOST") or "").strip():
        channels["smtp"] = {"name": "smtp", "type": "smtp", "description": "环境变量配置的 SMTP 邮件渠道"}

    cfg_fp = _notify_dir() / "channels.json"
    if cfg_fp.is_file():
        try:
            raw = json.loads(cfg_fp.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict):
                        channels[k] = {"name": k, **v}
        except Exception:
            pass
    return channels


def list_inbox_notifications(limit: int = 30) -> list[dict[str, Any]]:
    fp = _notify_dir() / "inbox.json"
    if not fp.is_file():
        return []
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        return list(reversed(data[-limit:])) if isinstance(data, list) else []
    except Exception:
        return []


def send_notification(
    db,
    agent,
    action: str = "send",
    *,
    channel: str = "in_app",
    title: str = "",
    content: str = "",
    recipient: str = "",
) -> str:
    act = (action or "send").strip().lower()
    channels = _load_channels()

    if act == "list_channels":
        lines = ["【已配置的通知渠道白名单】"]
        for k, v in channels.items():
            lines.append(f"- {k}（类型: {v.get('type')}）: {v.get('description') or ''}")
        return "\n".join(lines)

    if act != "send":
        return f"未知 action: {act}（支持 list_channels / send）"

    ch_name = (channel or "in_app").strip() or "in_app"
    ch = channels.get(ch_name)
    if not ch:
        return f"[send_notification] 渠道 '{ch_name}' 不在白名单内。可用渠道: {list(channels)}"

    safe_title = _redact_sensitive((title or "Agent 通知").strip()[:120])
    safe_content = _redact_sensitive((content or "").strip()[:4000])
    if not safe_content:
        return "[send_notification] 通知内容 content 不能为空。"

    ch_type = ch.get("type", "in_app")
    now_iso = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    nid = f"ntf_{secrets.token_hex(4)}"

    if ch_type == "in_app":
        with _NOTIFY_LOCK:
            fp = _notify_dir() / "inbox.json"
            inbox = []
            if fp.is_file():
                try:
                    inbox = json.loads(fp.read_text(encoding="utf-8"))
                except Exception:
                    inbox = []
            inbox.append({
                "id": nid,
                "channel": ch_name,
                "title": safe_title,
                "content": safe_content,
                "recipient": (recipient or "all").strip(),
                "sender": getattr(agent, "name", None) or "orchestrator",
                "sent_at": now_iso,
            })
            inbox = inbox[-200:]
            fp.write_text(json.dumps(inbox, ensure_ascii=False, indent=2), encoding="utf-8")
        delivery_note = f"已写入站内通知中心（id={nid}）"
    elif ch_type == "webhook":
        url = (ch.get("url") or "").strip()
        ok, reason = p0_tools_service._validate_public_url(url)
        if not ok:
            return f"[send_notification] Webhook URL 被安全策略拦截: {reason}"
        payload = {
            "msgtype": "markdown",
            "title": safe_title,
            "text": f"### {safe_title}\n{safe_content}",
            "markdown": {"title": safe_title, "text": f"### {safe_title}\n{safe_content}"},
        }
        try:
            r = httpx.post(url, json=payload, timeout=10.0, trust_env=False)
            r.raise_for_status()
            delivery_note = f"Webhook 推送成功 (HTTP {r.status_code})"
        except Exception as exc:
            return f"[send_notification] Webhook 推送失败: {type(exc).__name__}: {exc}"
    elif ch_type == "smtp":
        to_addr = (recipient or os.environ.get("AWS_SMTP_DEFAULT_TO") or "").strip()
        if not to_addr:
            return "[send_notification] SMTP 渠道需要指定 recipient 收件邮箱。"
        try:
            msg = MIMEText(safe_content, "plain", "utf-8")
            msg["Subject"] = safe_title
            msg["From"] = os.environ.get("AWS_SMTP_FROM") or os.environ.get("AWS_SMTP_USER", "")
            msg["To"] = to_addr
            host = os.environ.get("AWS_SMTP_HOST", "")
            port = int(os.environ.get("AWS_SMTP_PORT", "465"))
            with smtplib.SMTP_SSL(host, port, timeout=10) as srv:
                user = os.environ.get("AWS_SMTP_USER", "")
                pwd = os.environ.get("AWS_SMTP_PASS", "")
                if user and pwd:
                    srv.login(user, pwd)
                srv.sendmail(msg["From"], [to_addr], msg.as_string())
            delivery_note = f"邮件已发送至 {to_addr}"
        except Exception as exc:
            return f"[send_notification] 邮件发送失败: {type(exc).__name__}: {exc}"
    else:
        return f"[send_notification] 不支持的渠道类型: {ch_type}"

    if db is not None:
        try:
            audit(db, actor=getattr(agent, "name", None) or "orchestrator", action="send_notification", resource=ch_name, detail={"id": nid, "title": safe_title})
            db.commit()
        except Exception:
            pass
    return f"[send_notification] {delivery_note}（标题：{safe_title}，已执行隐私脱敏）。"


# ── 3. sql_query（受控只读 SQL 查询 + 预置建筑台账演示库）────────────────────

_FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|REPLACE|GRANT|REVOKE|ATTACH|DETACH|PRAGMA|EXEC|EXECUTE|CALL|LOAD_FILE|OUTFILE|DUMPFILE|INTO\s+OUTFILE)\b",
    re.I,
)


def _sql_dir() -> Path:
    d = ensure_outputs() / "_sql_sources"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ensure_demo_sqlite() -> Path:
    db_path = _sql_dir() / "demo_projects.db"
    if db_path.is_file():
        return db_path
    with _SQL_LOCK:
        if db_path.is_file():
            return db_path
        conn = sqlite3.connect(str(db_path))
        try:
            cur = conn.cursor()
            cur.executescript(
                """
                CREATE TABLE projects (
                    id INTEGER PRIMARY KEY,
                    project_code TEXT NOT NULL,
                    project_name TEXT NOT NULL,
                    region TEXT NOT NULL,
                    manager TEXT NOT NULL,
                    budget_wan REAL NOT NULL,
                    actual_cost_wan REAL NOT NULL,
                    progress_pct REAL NOT NULL,
                    delay_days INTEGER NOT NULL,
                    status TEXT NOT NULL
                );
                CREATE TABLE milestones (
                    id INTEGER PRIMARY KEY,
                    project_code TEXT NOT NULL,
                    milestone_name TEXT NOT NULL,
                    planned_date TEXT NOT NULL,
                    actual_date TEXT,
                    state TEXT NOT NULL
                );
                INSERT INTO projects VALUES
                    (1, 'PRJ-2026-01', '智慧工地一期', '华东', '张工', 680.0, 745.0, 92.0, 12, '进行中'),
                    (2, 'PRJ-2026-02', 'BIM协同平台建设', '华东', '李工', 520.0, 490.0, 85.0, 0, '进行中'),
                    (3, 'PRJ-2026-03', '滨海大桥监测升级', '华南', '王工', 890.0, 1020.0, 78.0, 21, '风险预警'),
                    (4, 'PRJ-2026-04', '轨交站点安全改造', '华北', '赵工', 450.0, 438.0, 100.0, 0, '已竣工'),
                    (5, 'PRJ-2026-05', '园区绿色低碳改造', '华东', '张工', 610.0, 695.0, 70.0, 18, '风险预警'),
                    (6, 'PRJ-2026-06', '市政管网数字孪生', '西南', '陈工', 380.0, 360.0, 88.0, 3, '进行中');
                INSERT INTO milestones VALUES
                    (1, 'PRJ-2026-01', '传感器布设验收', '2026-10-15', '2026-10-27', '已延期完成'),
                    (2, 'PRJ-2026-03', '主跨结构荷载联调', '2026-11-20', NULL, '延期中'),
                    (3, 'PRJ-2026-05', '光伏储能并网验收', '2026-11-30', NULL, '延期中'),
                    (4, 'PRJ-2026-04', '竣工结算归档', '2026-12-01', '2026-11-28', '提前完成');
                """
            )
            conn.commit()
        finally:
            conn.close()
    return db_path


def _load_sql_sources() -> dict[str, dict[str, Any]]:
    demo_path = _ensure_demo_sqlite()
    sources: dict[str, dict[str, Any]] = {
        "demo_projects": {
            "name": "demo_projects",
            "dialect": "sqlite",
            "path": str(demo_path),
            "description": "预置建筑工程项目台账只读演示库（含 projects 项目台账、milestones 里程碑两张表）",
        }
    }
    env_url = (os.environ.get("AWS_SQL_READONLY_URL") or "").strip()
    if env_url and "agent_work_system" not in env_url:
        sources["biz_readonly"] = {
            "name": "biz_readonly",
            "dialect": "sqlalchemy",
            "url": env_url,
            "description": "环境变量 AWS_SQL_READONLY_URL 配置的只读业务数据库",
        }
    cfg_fp = _sql_dir() / "sources.json"
    if cfg_fp.is_file():
        try:
            raw = json.loads(cfg_fp.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict) and "agent_work_system" not in str(v.get("url", "")):
                        sources[k] = {"name": k, **v}
        except Exception:
            pass
    return sources


def _validate_readonly_sql(sql: str) -> tuple[bool, str]:
    clean = (sql or "").strip()
    if not clean:
        return False, "SQL 语句不能为空"
    # 剥离末尾单个分号后，严禁中间出现分号（防多语句注入）
    body = clean.rstrip(";").strip()
    if ";" in body:
        return False, "[SQL 安全拦截] 禁止执行多条 SQL 语句"
    if "--" in body or "/*" in body:
        return False, "[SQL 安全拦截] 为防注释绕过，请提交不含注释的纯 SELECT 语句"
    if not re.match(r"^(SELECT|WITH|EXPLAIN)\b", body, re.I):
        return False, "[SQL 安全拦截] 仅允许只读 SELECT / WITH / EXPLAIN 查询"
    m = _FORBIDDEN_SQL_RE.search(body)
    if m:
        return False, f"[SQL 安全拦截] 检测到禁止的写/管理关键字: {m.group(1)}"
    return True, body


def sql_query(
    db,
    agent,
    action: str = "query",
    *,
    source: str = "demo_projects",
    sql: str = "",
    limit: int = 100,
    export_csv: str = "",
    set_last_run_key_cb=None,
) -> str:
    act = (action or "query").strip().lower()
    sources = _load_sql_sources()

    if act == "list_sources":
        lines = ["【可用只读业务数据源】"]
        for k, v in sources.items():
            lines.append(f"- {k}（{v.get('dialect')}）: {v.get('description', '')}")
        return "\n".join(lines)

    src_key = (source or "demo_projects").strip() or "demo_projects"
    src = sources.get(src_key)
    if not src:
        return f"[sql_query] 数据源 '{src_key}' 未登记。可用数据源: {list(sources)}"

    if act == "schema":
        if src["dialect"] == "sqlite":
            conn = sqlite3.connect(f"file:{src['path']}?mode=ro", uri=True, timeout=5.0)
            try:
                cur = conn.cursor()
                tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()]
                lines = [f"【数据源 {src_key} 表结构（只读）】"]
                for t in tables:
                    cols = cur.execute(f"PRAGMA table_info({t})").fetchall()
                    col_desc = ", ".join(f"{c[1]}({c[2]})" for c in cols)
                    cnt = cur.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    lines.append(f"- {t}（{cnt} 行）: {col_desc}")
                return "\n".join(lines)
            finally:
                conn.close()
        else:
            from sqlalchemy import create_engine, inspect
            eng = create_engine(src["url"], pool_pre_ping=True)
            try:
                insp = inspect(eng)
                lines = [f"【数据源 {src_key} 表结构（只读）】"]
                for t in insp.get_table_names()[:40]:
                    cols = ", ".join(f"{c['name']}({c['type']})" for c in insp.get_columns(t))
                    lines.append(f"- {t}: {cols}")
                return "\n".join(lines)
            finally:
                eng.dispose()

    if act != "query":
        return f"[sql_query] 未知 action: {act}（支持 list_sources / schema / query）"

    ok, body_or_err = _validate_readonly_sql(sql)
    if not ok:
        return body_or_err

    row_lim = max(1, min(_MAX_SQL_ROWS, int(limit or 100)))
    exec_sql = body_or_err
    if not re.search(r"\bLIMIT\s+\d+", exec_sql, re.I) and re.match(r"^(SELECT|WITH)\b", exec_sql, re.I):
        exec_sql = f"{exec_sql} LIMIT {row_lim}"

    t0 = time.monotonic()
    cols: list[str] = []
    rows: list[tuple] = []
    try:
        if src["dialect"] == "sqlite":
            conn = sqlite3.connect(f"file:{src['path']}?mode=ro", uri=True, timeout=5.0)
            try:
                cur = conn.cursor()
                cur.execute(exec_sql)
                cols = [d[0] for d in (cur.description or [])]
                rows = cur.fetchmany(row_lim)
            finally:
                conn.close()
        else:
            from sqlalchemy import create_engine, text as sqla_text
            eng = create_engine(src["url"], pool_pre_ping=True, connect_args={"connect_timeout": 8})
            try:
                with eng.connect() as conn:
                    res = conn.execute(sqla_text(exec_sql))
                    cols = list(res.keys())
                    rows = [tuple(r) for r in res.fetchmany(row_lim)]
            finally:
                eng.dispose()
    except Exception as exc:
        return f"[sql_query] 查询失败: {type(exc).__name__}: {exc}"

    dur_ms = int((time.monotonic() - t0) * 1000)
    if db is not None:
        try:
            audit(db, actor=getattr(agent, "name", None) or "orchestrator", action="sql_query", resource=src_key, detail={"rows": len(rows), "duration_ms": dur_ms})
            db.commit()
        except Exception:
            pass

    if not cols:
        return f"[sql_query] 查询完成（{dur_ms}ms），无返回列。"

    # 格式化为 Markdown 表格
    header = "| " + " | ".join(str(c) for c in cols) + " |"
    sep = "| " + " | ".join("---" for _ in cols) + " |"
    body_lines = [
        "| " + " | ".join(str("" if v is None else v).replace("|", "\\|").replace("\n", " ") for v in r) + " |"
        for r in rows
    ]
    out_lines = [f"[sql_query] source={src_key}, rows={len(rows)}, duration={dur_ms}ms", header, sep, *body_lines]

    if (export_csv or "").strip():
        fname = os.path.basename(export_csv.strip())
        if not fname.lower().endswith(".csv"):
            fname += ".csv"
        rk = f"sql-{int(time.time() * 1000)}-{secrets.token_hex(2)}"
        if set_last_run_key_cb:
            set_last_run_key_cb(rk)
        out_dir = run_output_dir(rk)
        target = out_dir / fname
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(cols)
        writer.writerows(rows)
        raw = buf.getvalue().encode("utf-8-sig")
        target.write_bytes(raw)
        out_lines.append(f"[交付文件] {fname}|/files/{rk}/{fname}|{len(raw)}")
    return "\n".join(out_lines)


# ── 4. browser_action（SSRF 防护网页结构化 DOM 提取）──────────────────────────

class _DOMInspector(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title = ""
        self._in_title = False
        self.links: list[dict[str, str]] = []
        self._cur_link: dict[str, str] | None = None
        self.forms: list[dict[str, Any]] = []
        self._cur_form: dict[str, Any] | None = None
        self.tables: list[list[list[str]]] = []
        self._cur_table: list[list[str]] | None = None
        self._cur_row: list[str] | None = None
        self._cur_cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        ad = dict(attrs)
        if t == "title":
            self._in_title = True
        elif t == "a" and ad.get("href"):
            href = urllib.parse.urljoin(self.base_url, ad["href"].strip())
            self._cur_link = {"text": "", "url": href}
        elif t == "form":
            self._cur_form = {
                "action": urllib.parse.urljoin(self.base_url, ad.get("action") or ""),
                "method": (ad.get("method") or "GET").upper(),
                "inputs": [],
            }
        elif t in ("input", "select", "textarea") and self._cur_form is not None:
            self._cur_form["inputs"].append({
                "tag": t,
                "name": ad.get("name") or ad.get("id") or "",
                "type": ad.get("type") or t,
                "placeholder": ad.get("placeholder") or "",
            })
        elif t == "table":
            self._cur_table = []
        elif t == "tr" and self._cur_table is not None:
            self._cur_row = []
        elif t in ("td", "th") and self._cur_row is not None:
            self._cur_cell = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t == "a" and self._cur_link is not None:
            self._cur_link["text"] = re.sub(r"\s+", " ", self._cur_link["text"]).strip()
            if self._cur_link["url"].startswith(("http://", "https://")):
                self.links.append(self._cur_link)
            self._cur_link = None
        elif t == "form" and self._cur_form is not None:
            self.forms.append(self._cur_form)
            self._cur_form = None
        elif t in ("td", "th") and self._cur_cell is not None and self._cur_row is not None:
            self._cur_row.append(re.sub(r"\s+", " ", "".join(self._cur_cell)).strip())
            self._cur_cell = None
        elif t == "tr" and self._cur_row is not None and self._cur_table is not None:
            if any(self._cur_row):
                self._cur_table.append(self._cur_row)
            self._cur_row = None
        elif t == "table" and self._cur_table is not None:
            if self._cur_table:
                self.tables.append(self._cur_table)
            self._cur_table = None

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if self._cur_link is not None:
            self._cur_link["text"] += data
        if self._cur_cell is not None:
            self._cur_cell.append(data)


def browser_action(action: str = "inspect", *, url: str = "", max_items: int = 30, timeout: int = 15) -> str:
    act = (action or "inspect").strip().lower()
    if act not in ("inspect", "extract_links", "extract_tables", "extract_forms"):
        return f"[browser_action] 未知 action: {act}（支持 inspect / extract_links / extract_tables / extract_forms）"

    ok, reason = p0_tools_service._validate_public_url(url)
    if not ok:
        return f"[browser_action] 被安全策略拒绝: {reason}"

    eff_timeout = max(3, min(30, int(timeout or 15)))
    lim = max(1, min(100, int(max_items or 30)))
    try:
        with httpx.Client(timeout=eff_timeout, follow_redirects=False, trust_env=False) as client:
            cur = url.strip()
            resp = None
            for _ in range(5):
                ok2, reason2 = p0_tools_service._validate_public_url(cur)
                if not ok2:
                    return f"[browser_action] 重定向被拒绝: {reason2}"
                resp = client.get(cur, headers={"User-Agent": "Mozilla/5.0 (compatible; AgentWokplatBrowser/1.0)"})
                if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                    cur = urllib.parse.urljoin(cur, resp.headers["location"])
                    continue
                break
            if resp is None or resp.status_code >= 400:
                return f"[browser_action] 页面加载失败: HTTP {getattr(resp, 'status_code', '?')} ({cur})"
            html_text = resp.content[:2 * 1024 * 1024].decode(resp.encoding or "utf-8", errors="replace")
    except Exception as exc:
        return f"[browser_action] 加载失败: {type(exc).__name__}: {exc}"

    dom = _DOMInspector(cur)
    dom.feed(html_text)
    dom.close()

    if act == "extract_links":
        lines = [f"[browser_action:links] {dom.title.strip() or cur}（共 {len(dom.links)} 条，展示前 {min(len(dom.links), lim)} 条）"]
        for it in dom.links[:lim]:
            lines.append(f"- [{it['text'] or '(无标题)'}]({it['url']})")
        return "\n".join(lines)

    if act == "extract_tables":
        if not dom.tables:
            return f"[browser_action:tables] 页面未检测到 HTML 表格: {cur}"
        lines = [f"[browser_action:tables] 检测到 {len(dom.tables)} 张表格"]
        for idx, tbl in enumerate(dom.tables[:5], 1):
            lines.append(f"\n### 表格 {idx}（{len(tbl)} 行）")
            for row in tbl[:lim]:
                lines.append("| " + " | ".join(row) + " |")
        return "\n".join(lines)

    if act == "extract_forms":
        if not dom.forms:
            return f"[browser_action:forms] 页面未检测到表单: {cur}"
        lines = [f"[browser_action:forms] 检测到 {len(dom.forms)} 个表单"]
        for idx, fm in enumerate(dom.forms[:10], 1):
            fields = ", ".join(f"{i['name'] or '(anon)'}:{i['type']}" for i in fm["inputs"][:15])
            lines.append(f"- 表单 {idx}: {fm['method']} {fm['action']} | 字段: {fields or '无'}")
        return "\n".join(lines)

    # inspect 综合概览
    _, clean_text = p0_tools_service._html_to_text(html_text)
    return (
        f"[browser_action:inspect] URL: {cur}\n"
        f"标题: {dom.title.strip() or '(无标题)'}\n"
        f"DOM 统计: 链接 {len(dom.links)} 个 · 表格 {len(dom.tables)} 张 · 表单 {len(dom.forms)} 个\n\n"
        f"正文摘要:\n{clean_text[:3000]}"
    )


# ── 5. vision_ocr（图片多模态识图与 OCR）─────────────────────────────────────

def vision_ocr(
    db,
    agent,
    path: str,
    *,
    prompt: str = "请详细识别并提取这张图片中的所有文字、表格数据与关键视觉信息。",
    last_run_key: str = "",
) -> str:
    from PIL import Image
    from ..config import get_settings

    target = p0_tools_service._resolve_output_file(path, last_run_key=last_run_key)
    if target is None:
        return f"[vision_ocr] 图片不存在或无权访问: {path}（仅允许读取 outputs/ 下上传或生成的图片）"
    ext = target.suffix.lower()
    if ext not in _IMAGE_EXTS:
        return f"[vision_ocr] 文件 {target.name} 不是图片格式（支持 {', '.join(sorted(_IMAGE_EXTS))}），文档请使用 file_read。"

    raw = target.read_bytes()
    if len(raw) > 10 * 1024 * 1024:
        return "[vision_ocr] 图片超过 10MB 上限，请先用 code_execute 压缩后再识别。"

    meta_line = ""
    try:
        with Image.open(io.BytesIO(raw)) as im:
            meta_line = f"图片元数据: {target.name} ({im.format}, {im.size[0]}x{im.size[1]}, mode={im.mode}, {len(raw)} bytes)"
    except Exception:
        meta_line = f"图片元数据: {target.name} ({len(raw)} bytes)"

    mime = {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    }.get(ext, "image/png")
    data_uri = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"

    s = get_settings()
    candidates: list[tuple[str, str, str]] = []
    v_model = (os.environ.get("AWS_VISION_MODEL") or "").strip()
    if s.qwen_base_url and s.qwen_api_key:
        candidates.append((s.qwen_base_url, s.qwen_api_key, v_model or s.qwen_model or "qwen-vl-max"))
    if s.anthropic_base_url and s.anthropic_auth_token:
        candidates.append((s.anthropic_base_url, s.anthropic_auth_token, v_model or s.anthropic_model))

    last_err = ""
    for base_url, api_key, model_id in candidates:
        endpoint = base_url.rstrip("/")
        if not endpoint.endswith("/chat/completions"):
            endpoint = f"{endpoint}/chat/completions" if endpoint.endswith("/v1") else f"{endpoint}/v1/chat/completions"
        try:
            r = httpx.post(
                endpoint,
                headers={"Authorization": f"Bearer {api_key}", "content-type": "application/json"},
                json={
                    "model": model_id,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt},
                                {"type": "image_url", "image_url": {"url": data_uri}},
                            ],
                        }
                    ],
                    "max_tokens": 2048,
                },
                timeout=45.0,
            )
            if r.status_code >= 400:
                last_err = f"HTTP {r.status_code}: {r.text[:200]}"
                continue
            data = r.json()
            msg = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            if msg:
                return f"[vision_ocr] {meta_line}\n识别模型: {model_id}\n\n{msg}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            continue

    return (
        f"[vision_ocr] {meta_line}\n"
        f"当前配置的文本模型网关暂未返回视觉识别结果（{last_err or '未配置多模态视觉模型'}）。"
        "可在 .env 配置支持多模态的 AWS_VISION_MODEL，或用 code_execute 对图片做像素/尺寸/裁剪分析。"
    )
