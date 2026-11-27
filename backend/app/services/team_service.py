"""Agent 团队协调服务。

设计（分层 A2A 协作）：
- 用户可自由组建 Agent 团队：leader（主理 Agent）+ members（成员）
- 主 Agent 需要团队协作时，只与 leader 通信（一次 A2A 调用）
- leader 在 AgentLoop 中自动获知团队成员的能力与 Skill 清单，按需通过 a2a_delegate 派发给最合适的成员
- 成员执行结果与交付文件回传给 leader，由 leader 综合整理后向主 Agent 交付最终结果
- 主 Agent 从不直接联系 members —— 它们对主 Agent 透明
"""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from ..models import A2ATask
from . import a2a_service
from .agent_store import read_team
from .audit_service import audit


def find_team_for_request(db: Session, text: str, explicit_team: str = "") -> dict | None:
    """根据请求中的团队名或描述匹配团队。简单实现：显式名优先，否则从描述中找团队名。"""
    from .agent_store import list_teams

    teams = list_teams()
    if explicit_team:
        return next((t for t in teams if t["name"] == explicit_team), None)
    t = (text or "").lower()
    for team in teams:
        if team["name"] in t or (team.get("description") and team["description"][:8] in t):
            return team
    return None


def delegate_to_team(db: Session, team: dict, user_text: str, trace_id: str, on_event=None, model: str = "") -> dict:
    """主 Agent → 团队主理 Agent 单次 A2A 通信；由 Leader 按成员能力自主派发并汇总交付。

    on_event: 转发主理与被派发成员的实时思考事件（带各自 sub_agent 标识）。
    model: 透传前端/主对话所选模型，使 Leader 与被派发成员统一使用同一模型。
    """
    leader = team["leader"]
    members = team.get("members") or []

    # 1. 主 Agent 只向团队 Leader 发起一个 A2A 任务（不盲目遍历所有成员）
    task, created = a2a_service.get_or_create_task(
        db,
        idempotency_key=f"team:{team['name']}:{trace_id}:{uuid.uuid4().hex[:8]}",
        direction="internal",
        agent_name=leader,
        trace_id=trace_id,
        message=(
            f"[主 Agent 派发任务 → 团队「{team['name']}」]\n"
            "请作为团队主理 Agent，根据以下用户需求判断需要调用哪些团队成员（通过 a2a_delegate 派发），"
            "收集成员执行结果并汇总整理后，向主 Agent 交付最终结论：\n\n"
            f"{user_text}"
        ),
    )
    if created and task.state == "submitted":
        task = a2a_service.run_internal_task(db, task, on_event=on_event, model=model)

    # 2. 收集 Leader 实际派发过的成员子任务（供审计与前端观测）
    child_tasks = (
        db.query(A2ATask)
        .filter(A2ATask.parent_task_id == task.id)
        .order_by(A2ATask.created_at.asc())
        .all()
    )
    member_results = [
        {"agent": ct.agent_name, "state": ct.state, "result": ct.result or ct.error or ""}
        for ct in child_tasks
    ]
    all_files: list[dict] = list(task.files or [])
    seen_urls = {f.get("download_url") for f in all_files}
    for ct in child_tasks:
        for f in (ct.files or []):
            if f.get("download_url") not in seen_urls:
                all_files.append(f)
                seen_urls.add(f.get("download_url"))

    # 3. 兜底保护：若 Leader 汇总步偶发失败但成员已成功产出结果，则回退交付成员成果，避免白白丢失
    effective_state = task.state
    reply = (task.result or "").strip()
    if effective_state != "completed" or not reply:
        ok_children = [ct for ct in child_tasks if ct.state == "completed" and (ct.result or "").strip()]
        if ok_children:
            reply = "\n\n".join(f"【{ct.agent_name} 执行结果】\n{ct.result.strip()}" for ct in ok_children)
            effective_state = "completed"
        else:
            reply = task.error or f"团队「{team['name']}」主理 Agent 未返回内容。"
    audit(
        db, "agent.team.delegate", target=f"team:{team['name']}",
        detail={
            "leader": leader,
            "configured_members": members,
            "invoked_members": [r["agent"] for r in member_results],
            "task_id": task.id,
            "model": model,
        },
    )
    db.commit()
    return {
        "reply": reply,
        "state": effective_state,
        "task_id": task.id,
        "delegations": [],
        "team": team["name"],
        "leader": leader,
        "leader_task_id": task.id,
        "member_results": member_results,
        "files": all_files,
    }
