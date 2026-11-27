"""AI PMO 六大 Skill 全链路双闭环端到端验证（在容器内直连真实 MySQL + 真实 RAG 接口）：
覆盖：
1. Skill 1 (requirement-feasibility): 建单 PENDING_DECISION → 审批 APPROVED
2. Skill 2 (execution-planning): 维护成员画像 → 派发子任务 ASSIGNED → 员工 Ack IN_PROGRESS
3. Skill 3 (progress-tracking): 催办 #1 → 催办 #2 → 第 3 次催办被防骚扰硬拦截 → 报卡点 BLOCKED → 解除阻塞
4. Skill 5 (deadline-circuit-breaker): 熔断升级 ESCALATED（生成客观时间线）→ 转派他人 REASSIGN（释放旧负载、重置催办次数）→ 新负责人 Ack
5. Skill 4 (deliverable-audit): 提交初审 AI_AUDITING → 存在 Fail 硬打回 IN_PROGRESS（返工+1）→ 重提全 Pass 推进 ADMIN_REVIEW
6. Skill 6 (project-closure): 管理者终审驳回（意见追加进 DoD 并退回）→ 再次初审 Pass → 管理者终审通过（自动归档 Qdrant 知识库 + 释放负载 + 项目自动 CLOSED）
最后清理所有测试数据（MySQL + 测试 RAG 文档），不污染生产库。
"""
import json
import shlex
import urllib.request
from app.db import get_session_factory
from app.models import PmoAuditLog, PmoMember, PmoProject, PmoTask
from app.services.tool_registry import _skill_script


def run(skill: str, script: str, args: str) -> dict:
    raw = _skill_script(None, None, skill, script, args)
    return json.loads(raw)


def main():
    pid = tid = doc_id = ""
    try:
        # 1. Skill 1: 立项与审批
        p1 = {
            "title": "全链路双闭环E2E测试项目", "feasibility_level": "HIGH", "difficulty_grade": "B",
            "estimated_days_min": 2, "estimated_days_max": 4, "executive_summary": "可行性高，建议启动。",
            "modules": [{"module_name": "核心文档交付", "deliverable_type": "Markdown", "complexity": "B", "est_days": 2}],
            "core_risks": ["需核对预算口径"],
        }
        r1 = run("requirement-feasibility", "dispatch_decision_card.py", "--action create --payload " + shlex.quote(json.dumps(p1, ensure_ascii=False)))
        assert r1["ok"] and r1["status"] == "PENDING_DECISION", r1
        pid = r1["project_id"]
        r1b = run("requirement-feasibility", "dispatch_decision_card.py", f"--action decide --project-id {pid} --decision APPROVE --note 同意")
        assert r1b["ok"] and r1b["to_status"] == "APPROVED", r1b

        # 2. Skill 2: 花名册 + 派发 + Ack
        run("execution-planning", "plan_and_dispatch.py", "--action upsert-member --payload " + shlex.quote(json.dumps(
            {"member_id": "u_e2e_1", "name": "张一", "role": "后端", "level": "Senior", "skills_tags": ["Python"], "available": True}, ensure_ascii=False)))
        run("execution-planning", "plan_and_dispatch.py", "--action upsert-member --payload " + shlex.quote(json.dumps(
            {"member_id": "u_e2e_2", "name": "李二", "role": "后端", "level": "Senior", "skills_tags": ["Python"], "available": True}, ensure_ascii=False)))
        r2 = run("execution-planning", "plan_and_dispatch.py", f"--action dispatch --project-id {pid} --payload " + shlex.quote(json.dumps({
            "tasks": [{
                "title": "竞品与预算分析报告", "assignee_id": "u_e2e_1", "deliverable_type": "Markdown",
                "difficulty_grade": "B", "deadline": "2026-12-10",
                "dod_criteria": ["包含竞品价格对比表", "包含下季度预算测算"],
            }]
        }, ensure_ascii=False)))
        assert r2["ok"] and r2["dispatched_count"] == 1, r2
        tid = r2["tasks"][0]["task_id"]
        assert run("execution-planning", "plan_and_dispatch.py", f"--action ack --task-id {tid} --accepted true")["to_status"] == "IN_PROGRESS"

        # 3. Skill 3: 催办 2 次 + 第 3 次硬拦截 + 卡点阻塞与解除
        assert run("progress-tracking", "nudge_and_track.py", f"--action nudge --task-id {tid} --message 第一次询问")["remind_count"] == 1
        assert run("progress-tracking", "nudge_and_track.py", f"--action nudge --task-id {tid} --message 第二次询问")["remind_count"] == 2
        r3_blk = run("progress-tracking", "nudge_and_track.py", f"--action nudge --task-id {tid} --message 第三次应被拦截")
        assert not r3_blk["ok"] and "防骚扰拦截" in r3_blk["error"], r3_blk
        assert run("progress-tracking", "nudge_and_track.py", f"--action report-blocker --task-id {tid} --reason 缺权限 --suggestion 开通只读库")["to_status"] == "BLOCKED"
        assert run("progress-tracking", "nudge_and_track.py", f"--action unblock --task-id {tid} --note 权限已开")["to_status"] == "IN_PROGRESS"

        # 4. Skill 5: 熔断升级 → 转派给李二 → 李二 Ack
        r5a = run("deadline-circuit-breaker", "circuit_breaker.py", f"--action escalate --task-id {tid} --reason 超期且催办满2次")
        assert r5a["ok"] and r5a["to_status"] == "ESCALATED" and len(r5a["evidence_timeline"]) >= 4, r5a
        r5b = run("deadline-circuit-breaker", "circuit_breaker.py", f"--action resolve --task-id {tid} --decision REASSIGN --new-assignee u_e2e_2 --new-deadline 2026-12-12 --note 转派李二")
        assert r5b["ok"] and r5b["to_status"] == "ASSIGNED", r5b
        assert run("execution-planning", "plan_and_dispatch.py", f"--action ack --task-id {tid} --accepted true")["to_status"] == "IN_PROGRESS"

        # 5. Skill 4: 初审 Fail 硬打回 → 补齐重提全 Pass → ADMIN_REVIEW
        r4a = run("deliverable-audit", "audit_deliverable.py", f"--action fetch --task-id {tid} --content " + shlex.quote("第一版草稿：仅包含竞品价格对比表，暂无预算。"))
        assert r4a["ok"] and r4a["status"] == "AI_AUDITING", r4a
        r4b = run("deliverable-audit", "audit_deliverable.py", f"--action submit-audit --task-id {tid} --payload " + shlex.quote(json.dumps({
            "results": [
                {"criterion": "包含竞品价格对比表", "passed": True, "evidence": "有对比表"},
                {"criterion": "包含下季度预算测算", "passed": False, "evidence": "缺失预算"},
            ],
            "summary": "缺少预算部分，打回补充。",
        }, ensure_ascii=False)))
        assert r4b["ok"] and not r4b["audit_passed"] and r4b["to_status"] == "IN_PROGRESS", r4b

        run("deliverable-audit", "audit_deliverable.py", f"--action fetch --task-id {tid} --content " + shlex.quote("第二版终稿：包含完整竞品价格对比表，以及下季度预算测算 4.2 万元。"))
        r4c = run("deliverable-audit", "audit_deliverable.py", f"--action submit-audit --task-id {tid} --payload " + shlex.quote(json.dumps({
            "results": [
                {"criterion": "包含竞品价格对比表", "passed": True, "evidence": "第1段"},
                {"criterion": "包含下季度预算测算", "passed": True, "evidence": "4.2万元"},
            ],
            "summary": "两项 DoD 全部达标，预算控制在 4.2 万元以内，建议终审通过。",
        }, ensure_ascii=False)))
        assert r4c["ok"] and r4c["audit_passed"] and r4c["to_status"] == "ADMIN_REVIEW", r4c

        # 6. Skill 6: 终审驳回(追加DoD) → 再次初审 Pass → 终审通过(归档RAG + 项目自动 CLOSED)
        r6a = run("project-closure", "close_and_archive.py", f"--action review --task-id {tid} --decision REJECT --feedback 补充风险应对章节")
        assert r6a["ok"] and r6a["to_status"] == "IN_PROGRESS", r6a
        run("deliverable-audit", "audit_deliverable.py", f"--action fetch --task-id {tid} --content " + shlex.quote("第三版终稿：竞品对比表 + 预算 4.2 万 + 风险应对章节。"))
        run("deliverable-audit", "audit_deliverable.py", f"--action submit-audit --task-id {tid} --payload " + shlex.quote(json.dumps({
            "results": [{"criterion": "全部含新增DoD", "passed": True, "evidence": "已补齐风险应对"}],
            "summary": "全部三项达标，建议通过。",
        }, ensure_ascii=False)))
        r6b = run("project-closure", "close_and_archive.py", f"--action review --task-id {tid} --decision APPROVE --archive-content " + shlex.quote("第三版终稿：竞品对比表 + 预算 4.2 万 + 风险应对章节。"))
        assert r6b["ok"] and r6b["to_status"] == "CLOSED" and r6b["project_closed"] is True, r6b
        doc_id = (r6b.get("rag_archive") or {}).get("doc_id", "")
        print("FULL 6-SKILL DUAL-LOOP E2E PASSED ✓", {"project_id": pid, "task_id": tid, "rag_archive": r6b.get("rag_archive")})
    finally:
        s = get_session_factory()()
        if tid or pid:
            s.query(PmoAuditLog).filter(PmoAuditLog.entity_id.in_([x for x in (pid, tid) if x])).delete(synchronize_session=False)
        if tid:
            s.query(PmoTask).filter(PmoTask.task_id == tid).delete()
        if pid:
            s.query(PmoProject).filter(PmoProject.project_id == pid).delete()
        s.query(PmoMember).filter(PmoMember.member_id.in_(["u_e2e_1", "u_e2e_2"])).delete(synchronize_session=False)
        s.commit()
        s.close()
        if doc_id:
            try:
                req = urllib.request.Request(f"http://127.0.0.1:8000/rag/documents/{doc_id}", method="DELETE")
                urllib.request.urlopen(req, timeout=10)
            except Exception:
                pass


if __name__ == "__main__":
    main()
