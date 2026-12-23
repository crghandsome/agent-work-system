"""长期记忆（LTM）本体图谱 REST API：服务于 DSH 插件运行时与前端 3D 本体图谱可视化控制台。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..services import ltm_neo4j_store as store
from ..services import ltm_service

router = APIRouter(prefix="/api/ltm", tags=["long-term-memory"])


class RecallReq(BaseModel):
    entities: list[str] = Field(default_factory=list)
    template: str = "entity_neighborhood"
    intent_query: str = ""
    max_hops: int = 2
    include_superseded: bool = False
    user_scope: str = "user:default"
    business_scope: str = "business:default"
    domain_packs: list[str] | None = None


class RememberReq(BaseModel):
    kind: str = "entity"
    layer: str = "business"
    entity_type: str = "BusinessRule"
    name: str
    content: str = ""
    aliases: list[str] = Field(default_factory=list)
    rigidity: str = "HARD"
    trigger_when: str = ""
    reason_why: str = ""
    anchor_entities: list[str] = Field(default_factory=list)
    relations: list[dict[str, Any]] = Field(default_factory=list)
    subject_id: str = ""
    session_id: str = ""


class ForgetReq(BaseModel):
    name_or_id: str
    reason: str = "用户要求遗忘"


class EntityUpsertReq(BaseModel):
    node_id: str | None = None
    layer: str = "business"
    scope_id: str = "business:default"
    subject_id: str = ""
    entity_type: str = "Project"
    canonical_name: str
    aliases: list[str] = Field(default_factory=list)
    summary_md: str = ""
    attributes: dict[str, Any] = Field(default_factory=dict)
    validity: str = "ACTIVE"
    rigidity: str = "SOFT"
    status: str = "IN_PROGRESS"
    confidence: float = 0.9


class EntityPatchReq(BaseModel):
    canonical_name: str | None = None
    aliases: list[str] | None = None
    summary_md: str | None = None
    validity: str | None = None
    rigidity: str | None = None
    status: str | None = None
    entity_type: str | None = None
    subject_id: str | None = None


class SupersedeReq(BaseModel):
    old_node_id: str
    canonical_name: str
    summary_md: str
    aliases: list[str] = Field(default_factory=list)
    rigidity: str = "SOFT"
    reason: str = ""
    session_id: str = ""


class MergeReq(BaseModel):
    source_id: str
    target_id: str


class RelationReq(BaseModel):
    src_id: str
    rel_type: str = "RELATES_TO"
    dst_id: str
    weight: float = 1.0
    reason: str = ""
    proposed_rel: str = ""


class ExperienceUpsertReq(BaseModel):
    node_id: str | None = None
    scope_id: str = "business:default"
    subject_id: str = ""
    title: str
    trigger_when: str
    action_do: str
    reason_why: str = ""
    boundary: str = ""
    verified_count: int = 1
    anchor_ids: list[str] = Field(default_factory=list)


class VerifyExpReq(BaseModel):
    session_id: str = ""
    brief: str = ""


class ProposalReq(BaseModel):
    layer: str = "business"
    kind: str = "NODE_LABEL"
    proposed_name: str
    description: str = ""
    session_id: str = "manual"
    sample_node_id: str = ""


class PruneReq(BaseModel):
    inactive_days: int = 60
    archive_superseded: bool = True
    deprecate_cold_labels: bool = True


class PackImportReq(BaseModel):
    yaml_text: str


def _require_neo4j():
    if not store.is_available():
        raise HTTPException(status_code=503, detail="Neo4j 长期记忆图库暂不可用，请检查 neo4j 容器状态")


@router.get("/health")
def ltm_health():
    ok = store.is_available()
    rev = store.get_graph_revision() if ok else {}
    return {"ok": ok, "neo4j": ok, **rev}


@router.get("/graph/revision")
def ltm_graph_revision():
    _require_neo4j()
    return store.get_graph_revision()


@router.get("/subjects")
def ltm_list_subjects(include_archived: bool = Query(False)):
    _require_neo4j()
    return {
        "ok": True,
        "self_subject_id": store.get_self_subject_id(),
        "subjects": store.list_subjects(include_archived=include_archived),
    }


@router.post("/subjects/backfill")
def ltm_backfill_subjects():
    _require_neo4j()
    return store.backfill_subject_ids(actor="user_ui")


@router.get("/graph")
def ltm_full_graph(
    include_superseded: bool = Query(True),
    include_archived: bool = Query(False),
    subject_id: str | None = Query(None),
):
    _require_neo4j()
    return store.get_full_graph(
        include_superseded=include_superseded,
        include_archived=include_archived,
        subject_id=subject_id,
    )


@router.get("/directory")
def ltm_directory(
    user_scope: str = Query("user:default"),
    business_scope: str = Query("business:default"),
):
    _require_neo4j()
    text = ltm_service.build_zone_b_prompt(user_scope=user_scope, business_scope=business_scope)
    return {"ok": True, "prompt": text}


@router.post("/recall")
def ltm_recall(req: RecallReq):
    _require_neo4j()
    return ltm_service.recall_ontology_memory(
        entities=req.entities,
        template=req.template,
        intent_query=req.intent_query,
        max_hops=req.max_hops,
        include_superseded=req.include_superseded,
        user_scope=req.user_scope,
        business_scope=req.business_scope,
        domain_packs=req.domain_packs,
    )


@router.post("/remember")
def ltm_remember(req: RememberReq):
    _require_neo4j()
    return ltm_service.remember_memory(
        kind=req.kind,
        layer=req.layer,
        entity_type=req.entity_type,
        name=req.name,
        content=req.content,
        aliases=req.aliases,
        rigidity=req.rigidity,
        trigger_when=req.trigger_when,
        reason_why=req.reason_why,
        anchor_entities=req.anchor_entities,
        relations=req.relations,
        subject_id=req.subject_id,
        session_id=req.session_id,
    )


@router.post("/forget")
def ltm_forget(req: ForgetReq):
    _require_neo4j()
    return ltm_service.forget_memory(req.name_or_id, reason=req.reason)


@router.post("/entities")
def ltm_upsert_entity(req: EntityUpsertReq):
    _require_neo4j()
    node = ltm_service.create_or_update_entity(
        node_id=req.node_id,
        layer=req.layer,
        scope_id=req.scope_id,
        subject_id=req.subject_id,
        entity_type=req.entity_type,
        canonical_name=req.canonical_name,
        aliases=req.aliases,
        summary_md=req.summary_md,
        attributes=req.attributes,
        validity=req.validity,
        rigidity=req.rigidity,
        status=req.status,
        confidence=req.confidence,
        actor="user_ui",
    )
    return {"ok": True, "node": node}


@router.patch("/entities/{node_id}")
def ltm_patch_entity(node_id: str, req: EntityPatchReq):
    _require_neo4j()
    cur = store.get_node_by_id(node_id)
    if not cur:
        raise HTTPException(status_code=404, detail=f"节点不存在: {node_id}")
    if cur.get("layer") == "experience":
        exp = ltm_service.create_or_update_experience(
            node_id=node_id,
            scope_id=cur.get("scope_id", "business:default"),
            subject_id=req.subject_id if req.subject_id is not None else cur.get("subject_id", ""),
            title=req.canonical_name if req.canonical_name is not None else cur.get("title", ""),
            trigger_when=cur.get("trigger_when", ""),
            action_do=req.summary_md if req.summary_md is not None else cur.get("action_do", ""),
            reason_why=cur.get("reason_why", ""),
            boundary=cur.get("boundary", ""),
            verified_count=int(cur.get("verified_count") or 1),
            actor="user_ui",
        )
        if req.validity and req.validity != exp.get("validity"):
            exp = store.update_node_validity(node_id, req.validity, reason="ui_patch", actor="user_ui") or exp
        return {"ok": True, "node": exp}

    node = ltm_service.create_or_update_entity(
        node_id=node_id,
        layer=cur.get("layer", "business"),
        scope_id=cur.get("scope_id", "business:default"),
        subject_id=req.subject_id if req.subject_id is not None else cur.get("subject_id", ""),
        entity_type=req.entity_type if req.entity_type is not None else cur.get("entity_type", "Project"),
        canonical_name=req.canonical_name if req.canonical_name is not None else cur.get("canonical_name", ""),
        aliases=req.aliases if req.aliases is not None else (cur.get("aliases") or []),
        summary_md=req.summary_md if req.summary_md is not None else (cur.get("summary_md") or ""),
        validity=req.validity if req.validity is not None else cur.get("validity", "ACTIVE"),
        rigidity=req.rigidity if req.rigidity is not None else cur.get("rigidity", "SOFT"),
        status=req.status if req.status is not None else cur.get("status", "IN_PROGRESS"),
        confidence=float(cur.get("confidence") or 0.9),
        actor="user_ui",
    )
    return {"ok": True, "node": node}


@router.delete("/entities/{node_id}")
def ltm_delete_entity(node_id: str, hard: bool = Query(False)):
    _require_neo4j()
    if hard:
        ok = store.hard_delete_node(node_id, reason="ui_hard_delete", actor="user_ui")
        if not ok:
            raise HTTPException(status_code=404, detail="节点不存在")
        return {"ok": True, "deleted": node_id, "hard": True}
    updated = store.update_node_validity(node_id, "ARCHIVED", reason="ui_archive", actor="user_ui")
    if not updated:
        raise HTTPException(status_code=404, detail="节点不存在")
    return {"ok": True, "node": updated, "hard": False}


@router.post("/entities/supersede")
def ltm_supersede_entity(req: SupersedeReq):
    _require_neo4j()
    old = store.get_node_by_id(req.old_node_id)
    if not old:
        raise HTTPException(status_code=404, detail="旧节点不存在")
    vec = ltm_service._embed_text(f"{req.canonical_name} {' '.join(req.aliases)} {req.summary_md}")
    res = store.supersede_entity(
        old_node_id=req.old_node_id,
        new_entity_kwargs={
            "layer": old.get("layer", "business"),
            "scope_id": old.get("scope_id", "business:default"),
            "entity_type": old.get("entity_type", "Decision"),
            "canonical_name": req.canonical_name,
            "aliases": req.aliases,
            "summary_md": req.summary_md,
            "rigidity": req.rigidity,
            "embedding": vec,
        },
        reason=req.reason,
        source_session_id=req.session_id,
        actor="user_ui",
    )
    return {"ok": True, **res}


@router.post("/entities/merge")
def ltm_merge_entities(req: MergeReq):
    _require_neo4j()
    try:
        merged = store.merge_entities(req.source_id, req.target_id, actor="user_ui")
        return {"ok": True, "node": merged}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/relations")
def ltm_create_relation(req: RelationReq):
    _require_neo4j()
    try:
        rel = store.create_relation(
            req.src_id,
            req.rel_type,
            req.dst_id,
            weight=req.weight,
            reason=req.reason,
            proposed_rel=req.proposed_rel,
            actor="user_ui",
        )
        return {"ok": True, "relation": rel}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/relations")
def ltm_delete_relation(src_id: str = Query(...), rel_type: str = Query(...), dst_id: str = Query(...)):
    _require_neo4j()
    ok = store.delete_relation(src_id, rel_type, dst_id, actor="user_ui")
    return {"ok": ok}


@router.post("/experiences")
def ltm_upsert_experience(req: ExperienceUpsertReq):
    _require_neo4j()
    exp = ltm_service.create_or_update_experience(
        node_id=req.node_id,
        scope_id=req.scope_id,
        subject_id=req.subject_id,
        title=req.title,
        trigger_when=req.trigger_when,
        action_do=req.action_do,
        reason_why=req.reason_why,
        boundary=req.boundary,
        verified_count=req.verified_count,
        anchor_ids=req.anchor_ids,
        actor="user_ui",
    )
    return {"ok": True, "experience": exp}


@router.post("/experiences/{exp_id}/verify")
def ltm_verify_experience(exp_id: str, req: VerifyExpReq):
    _require_neo4j()
    try:
        exp = store.verify_experience(exp_id, session_id=req.session_id, brief=req.brief, actor="user_ui")
        return {"ok": True, "experience": exp}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/experiences/{exp_id}/promote")
def ltm_promote_experience(exp_id: str):
    _require_neo4j()
    try:
        res = ltm_service.promote_experience_to_ontology(exp_id, actor="user_ui")
        return {"ok": True, **res}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/proposals")
def ltm_list_proposals(status: str | None = Query(None)):
    _require_neo4j()
    return {"ok": True, "proposals": store.list_schema_proposals(status=status)}


@router.post("/proposals")
def ltm_create_proposal(req: ProposalReq):
    _require_neo4j()
    prop = ltm_service.evaluate_and_propose_schema(
        layer=req.layer,
        kind=req.kind,
        proposed_name=req.proposed_name,
        description=req.description,
        session_id=req.session_id,
        sample_node_id=req.sample_node_id,
    )
    return {"ok": True, "proposal": prop}


@router.post("/proposals/{proposal_id}/approve")
def ltm_approve_proposal(proposal_id: str):
    _require_neo4j()
    try:
        return {"ok": True, **store.approve_schema_proposal(proposal_id, actor="user_ui")}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/proposals/{proposal_id}/reject")
def ltm_reject_proposal(proposal_id: str, reason: str = Query("用户驳回")):
    _require_neo4j()
    try:
        return {"ok": True, "proposal": store.reject_schema_proposal(proposal_id, reason=reason, actor="user_ui")}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/prune")
def ltm_prune(req: PruneReq):
    _require_neo4j()
    return {
        "ok": True,
        **store.prune_ontology(
            inactive_days=req.inactive_days,
            archive_superseded=req.archive_superseded,
            deprecate_cold_labels=req.deprecate_cold_labels,
            actor="user_ui",
        ),
    }


@router.post("/packs/import")
def ltm_import_pack(req: PackImportReq):
    _require_neo4j()
    try:
        return ltm_service.import_domain_pack_yaml(req.yaml_text, actor="user_ui")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"导入行业包失败: {exc}")


@router.get("/audit")
def ltm_audit_logs(limit: int = Query(50, ge=1, le=200)):
    _require_neo4j()
    return {"ok": True, "logs": store.list_audit_logs(limit=limit)}
