"""纯 Neo4j 5.x 单库长期记忆（LTM）图谱存储引擎。

统一承载：
1. 三大 Ontology 实体节点（:LtmNode:EntityNode:<Type>）与有向逻辑关系边；
2. 独立经验记忆卡节点（:LtmNode:Experience）与 :ANCHORED_TO 跨层挂载边；
3. 原生 HNSW 向量索引（1024 维 bge-m3）与原生 Lucene 全文索引；
4. 内置系统治理节点：:LtmSchema（三层本体蓝图）、:SchemaProposal（自生长蓄水池）、:LtmAuditLog（演化审计快照）。
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from typing import Any

from neo4j import GraphDatabase, Driver

from ..config import get_settings

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]{0,47}$")

# 默认三层合法本体标签与关系白名单
DEFAULT_SCHEMAS: list[dict[str, Any]] = [
    {
        "pack_key": "person:default",
        "layer": "person",
        "title": "用户画像与生活协作本体",
        "version": "1.1.0",
        "extends_pack": "",
        "allowed_labels": [
            "Self",
            "Person",
            "OrgGroup",
            "PersonTrait",
            "Health",
            "Sports",
            "Education",
            "Family",
            "Diet",
            "Hobby",
            "Finance",
            "Lifestyle",
        ],
        "allowed_rels": [
            "BELONGS_TO",
            "REPORTS_TO",
            "COLLABORATES_WITH",
            "OWNS",
            "STAKEHOLDER_OF",
            "EXPERT_IN",
            "PREFERS_RULE",
            "FAMILY_OF",
            "ALLERGIC_TO",
            "LIKES",
            "DISLIKES",
            "PRACTICES",
            "STUDIED_AT",
            "LIVES_IN",
            "RELATES_TO",
        ],
        "deprecated_labels": [],
        "governance": {
            "Self": {"mode": "UPSERT", "decay": False},
            "Person": {"mode": "UPSERT", "decay": False},
            "OrgGroup": {"mode": "UPSERT", "decay": False},
            "PersonTrait": {"mode": "UPSERT", "decay": False},
            "Health": {"mode": "UPSERT", "decay": False},
            "Sports": {"mode": "UPSERT", "decay": False},
            "Education": {"mode": "UPSERT", "decay": False},
            "Family": {"mode": "UPSERT", "decay": False},
            "Diet": {"mode": "UPSERT", "decay": False},
            "Hobby": {"mode": "UPSERT", "decay": True},
            "Finance": {"mode": "UPSERT", "decay": False},
            "Lifestyle": {"mode": "UPSERT", "decay": False},
            "allow_new_node_labels": False,
            "max_labels": 20,
            "max_rels": 25,
        },
        "enabled": True,
    },
    {
        "pack_key": "domain:construction_labor",
        "layer": "domain",
        "title": "建筑劳务与工资保障行业本体",
        "version": "1.0.0",
        "extends_pack": "",
        "allowed_labels": ["DomainConcept", "DomainRule", "DomainStage"],
        "allowed_rels": [
            "IS_A",
            "ALIAS_OF",
            "GOVERNS",
            "PRECEDES",
            "RELATES_TO",
        ],
        "deprecated_labels": [],
        "governance": {
            "DomainConcept": {"mode": "UPSERT", "decay": False},
            "DomainRule": {"mode": "SUPERSEDE", "decay": False},
            "DomainStage": {"mode": "UPSERT", "decay": False},
            "allow_new_node_labels": False,
            "require_human_approval": True,
            "max_labels": 12,
            "max_rels": 15,
        },
        "enabled": True,
    },
    {
        "pack_key": "business:default",
        "layer": "business",
        "title": "公司与个人业务运作本体",
        "version": "1.0.0",
        "extends_pack": "domain:construction_labor",
        "allowed_labels": [
            "BusinessLine",
            "BusinessRule",
            "BusinessSystem",
            "Project",
            "Decision",
            "Episode",
            "Commitment",
            "CandidateEntity",
        ],
        "allowed_rels": [
            "PART_OF",
            "CONSTRAINED_BY",
            "USES_SYSTEM",
            "SUPERSEDES",
            "BLOCKED_BY",
            "FOLLOWS_UP",
            "DERIVED_FROM",
            "EXTENDS",
            "SPECIALIZES",
            "IN_DOMAIN",
            "OWNS",
            "STAKEHOLDER_OF",
            "RELATES_TO",
        ],
        "deprecated_labels": [],
        "governance": {
            "BusinessLine": {"mode": "UPSERT", "decay": False},
            "BusinessRule": {"mode": "SUPERSEDE", "decay": False},
            "BusinessSystem": {"mode": "UPSERT", "decay": False},
            "Project": {"mode": "UPSERT", "decay": True},
            "Decision": {"mode": "SUPERSEDE", "decay": True},
            "Episode": {"mode": "APPEND", "decay": True},
            "Commitment": {"mode": "UPSERT", "decay": True},
            "allow_new_node_labels": True,
            "max_labels": 20,
            "max_rels": 25,
        },
        "enabled": True,
    },
]

_driver_lock = threading.Lock()
_driver: Driver | None = None
_schema_initialized = False


def _now_ts() -> int:
    return int(time.time())


def _safe_ident(name: str, fallback: str = "CustomEntity") -> str:
    s = str(name or "").strip()
    if _SAFE_IDENT_RE.match(s):
        return s
    cleaned = re.sub(r"[^A-Za-z0-9_\u4e00-\u9fff]", "_", s).strip("_")
    if cleaned and cleaned[0].isdigit():
        cleaned = "T_" + cleaned
    return cleaned[:48] if cleaned and _SAFE_IDENT_RE.match(cleaned[:48]) else fallback


def _safe_rel(name: str, fallback: str = "RELATES_TO") -> str:
    s = str(name or "").strip().upper()
    s = re.sub(r"[^A-Z0-9_\u4e00-\u9fff]", "_", s).strip("_")
    if s and s[0].isdigit():
        s = "R_" + s
    return s[:48] if s and _SAFE_IDENT_RE.match(s[:48]) else fallback


def new_node_id(prefix: str = "obj") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def get_driver() -> Driver:
    global _driver
    if _driver is not None:
        return _driver
    with _driver_lock:
        if _driver is None:
            s = get_settings()
            _driver = GraphDatabase.driver(
                s.neo4j_uri,
                auth=(s.neo4j_user, s.neo4j_password),
                connection_timeout=10.0,
                max_connection_lifetime=3600,
            )
    return _driver


def close_driver() -> None:
    global _driver, _schema_initialized
    with _driver_lock:
        if _driver is not None:
            try:
                _driver.close()
            except Exception:
                pass
            _driver = None
            _schema_initialized = False


def is_available() -> bool:
    try:
        drv = get_driver()
        with drv.session(database=get_settings().neo4j_database) as ses:
            rec = ses.run("RETURN 1 AS ok").single()
            return bool(rec and rec["ok"] == 1)
    except Exception:
        return False


def _run_write(cypher: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    drv = get_driver()
    with drv.session(database=get_settings().neo4j_database) as ses:
        res = ses.run(cypher, params or {})
        return [dict(r) for r in res]


def _run_read(cypher: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    drv = get_driver()
    with drv.session(database=get_settings().neo4j_database) as ses:
        res = ses.run(cypher, params or {})
        return [dict(r) for r in res]


def ensure_schema_and_indexes(embedding_dim: int | None = None) -> dict[str, Any]:
    """幂等初始化 Neo4j 唯一约束、Range/Fulltext/Vector 索引与默认三层 :LtmSchema。"""
    global _schema_initialized
    dim = int(embedding_dim or get_settings().embedding_dim or 1024)
    if dim <= 0:
        dim = 1024

    ddls = [
        "CREATE CONSTRAINT ltm_node_id_unique IF NOT EXISTS FOR (n:LtmNode) REQUIRE n.node_id IS UNIQUE",
        "CREATE CONSTRAINT ltm_schema_key_unique IF NOT EXISTS FOR (s:LtmSchema) REQUIRE s.pack_key IS UNIQUE",
        "CREATE CONSTRAINT ltm_proposal_id_unique IF NOT EXISTS FOR (p:SchemaProposal) REQUIRE p.proposal_id IS UNIQUE",
        "CREATE CONSTRAINT ltm_audit_id_unique IF NOT EXISTS FOR (a:LtmAuditLog) REQUIRE a.audit_id IS UNIQUE",
        "CREATE INDEX ltm_scope_layer_valid IF NOT EXISTS FOR (n:LtmNode) ON (n.layer, n.scope_id, n.validity)",
        "CREATE INDEX ltm_subject_idx IF NOT EXISTS FOR (n:LtmNode) ON (n.subject_id, n.layer, n.validity)",
        "CREATE INDEX ltm_canonical_name IF NOT EXISTS FOR (n:EntityNode) ON (n.scope_id, n.canonical_name)",
        "CREATE INDEX ltm_rigidity_idx IF NOT EXISTS FOR (n:LtmNode) ON (n.scope_id, n.rigidity, n.validity)",
        "CREATE INDEX ltm_exp_status IF NOT EXISTS FOR (e:Experience) ON (e.scope_id, e.status, e.verified_count)",
        "CREATE INDEX ltm_candidate_type IF NOT EXISTS FOR (c:CandidateEntity) ON (c.scope_id, c.proposed_type)",
        "CREATE FULLTEXT INDEX ltm_entity_fulltext_idx IF NOT EXISTS FOR (n:EntityNode) ON EACH [n.canonical_name, n.aliases_text, n.summary_md]",
        "CREATE FULLTEXT INDEX ltm_experience_fulltext_idx IF NOT EXISTS FOR (e:Experience) ON EACH [e.title, e.trigger_when, e.action_do]",
        (
            f"CREATE VECTOR INDEX ltm_entity_vec_idx IF NOT EXISTS "
            f"FOR (n:EntityNode) ON (n.embedding) "
            f"OPTIONS {{indexConfig: {{`vector.dimensions`: {dim}, `vector.similarity_function`: 'cosine'}}}}"
        ),
        (
            f"CREATE VECTOR INDEX ltm_experience_vec_idx IF NOT EXISTS "
            f"FOR (e:Experience) ON (e.embedding) "
            f"OPTIONS {{indexConfig: {{`vector.dimensions`: {dim}, `vector.similarity_function`: 'cosine'}}}}"
        ),
    ]
    errors: list[str] = []
    for ddl in ddls:
        try:
            _run_write(ddl)
        except Exception as exc:
            errors.append(f"{ddl[:60]}: {exc}")

    # 幂等写入默认三层本体蓝图
    now = _now_ts()
    for sc in DEFAULT_SCHEMAS:
        _run_write(
            """
            MERGE (s:LtmSchema {pack_key: $pack_key})
            ON CREATE SET
              s.layer = $layer,
              s.title = $title,
              s.version = $version,
              s.extends_pack = $extends_pack,
              s.allowed_labels = $allowed_labels,
              s.allowed_rels = $allowed_rels,
              s.deprecated_labels = $deprecated_labels,
              s.governance_json = $governance_json,
              s.enabled = $enabled,
              s.created_at = $now,
              s.updated_at = $now
            ON MATCH SET
              s.title = $title,
              s.version = $version,
              s.allowed_labels = coalesce(s.allowed_labels, []) + [x IN $allowed_labels WHERE NOT x IN coalesce(s.allowed_labels, [])],
              s.allowed_rels = coalesce(s.allowed_rels, []) + [x IN $allowed_rels WHERE NOT x IN coalesce(s.allowed_rels, [])],
              s.governance_json = $governance_json,
              s.updated_at = $now
            """,
            {
                "pack_key": sc["pack_key"],
                "layer": sc["layer"],
                "title": sc["title"],
                "version": sc["version"],
                "extends_pack": sc["extends_pack"],
                "allowed_labels": sc["allowed_labels"],
                "allowed_rels": sc["allowed_rels"],
                "deprecated_labels": sc["deprecated_labels"],
                "governance_json": json.dumps(sc["governance"], ensure_ascii=False),
                "enabled": sc["enabled"],
                "now": now,
            },
        )
    # 维护全局单调版本号节点（供 3D 前端轻量轮询同步）
    _run_write(
        """
        MERGE (m:LtmMeta {key: 'graph_revision'})
        ON CREATE SET m.revision = 1, m.updated_at = $now
        """,
        {"now": now},
    )
    _schema_initialized = True
    return {"ok": True, "embedding_dim": dim, "errors": errors}


def bump_revision(reason: str = "") -> int:
    now = _now_ts()
    rows = _run_write(
        """
        MERGE (m:LtmMeta {key: 'graph_revision'})
        ON CREATE SET m.revision = 1, m.updated_at = $now, m.last_reason = $reason
        ON MATCH SET m.revision = coalesce(m.revision, 0) + 1, m.updated_at = $now, m.last_reason = $reason
        RETURN m.revision AS rev
        """,
        {"now": now, "reason": reason[:200]},
    )
    return int(rows[0]["rev"]) if rows else 1


def get_graph_revision() -> dict[str, Any]:
    rows = _run_read(
        """
        OPTIONAL MATCH (m:LtmMeta {key: 'graph_revision'})
        OPTIONAL MATCH (n:LtmNode)
        WITH m, count(n) AS node_count
        OPTIONAL MATCH (:LtmNode)-[r]->(:LtmNode)
        WITH m, node_count, count(r) AS edge_count
        OPTIONAL MATCH (p:SchemaProposal) WHERE p.status IN ['INCUBATING', 'PENDING_APPROVAL']
        RETURN coalesce(m.revision, 0) AS revision,
               coalesce(m.updated_at, 0) AS updated_at,
               coalesce(m.last_reason, '') AS last_reason,
               node_count, edge_count, count(p) AS pending_proposals
        """
    )
    if not rows:
        return {"revision": 0, "updated_at": 0, "node_count": 0, "edge_count": 0, "pending_proposals": 0}
    return rows[0]


def write_audit(
    scope_id: str,
    op_type: str,
    target_node_id: str,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    reason: str = "",
    source_session_id: str = "",
    actor: str = "system",
) -> str:
    aid = new_node_id("aud")
    now = _now_ts()
    _run_write(
        """
        CREATE (a:LtmAuditLog {
            audit_id: $audit_id,
            scope_id: $scope_id,
            op_type: $op_type,
            target_node_id: $target_node_id,
            before_json: $before_json,
            after_json: $after_json,
            reason: $reason,
            source_session_id: $source_session_id,
            actor: $actor,
            created_at: $now
        })
        """,
        {
            "audit_id": aid,
            "scope_id": scope_id,
            "op_type": op_type,
            "target_node_id": target_node_id,
            "before_json": json.dumps(before or {}, ensure_ascii=False, default=str)[:4000],
            "after_json": json.dumps(after or {}, ensure_ascii=False, default=str)[:4000],
            "reason": reason[:300],
            "source_session_id": source_session_id,
            "actor": actor,
            "now": now,
        },
    )
    return aid


def _clean_node_dict(node_props: dict[str, Any], labels: list[str] | None = None) -> dict[str, Any]:
    d = dict(node_props or {})
    d.pop("embedding", None)
    if labels is not None:
        d["labels"] = [lb for lb in labels if lb not in ("LtmNode", "EntityNode")]
        if not d["labels"] and "Experience" in labels:
            d["labels"] = ["Experience"]
    if isinstance(d.get("attributes_json"), str):
        try:
            d["attributes"] = json.loads(d["attributes_json"])
        except Exception:
            d["attributes"] = {}
    if isinstance(d.get("evidence_cases_json"), str):
        try:
            d["evidence_cases"] = json.loads(d["evidence_cases_json"])
        except Exception:
            d["evidence_cases"] = []
    return d


# ─────────────────────────────────────────────────────────────
# Schema 蓝图读写
# ─────────────────────────────────────────────────────────────

def list_schemas() -> list[dict[str, Any]]:
    rows = _run_read(
        """
        MATCH (s:LtmSchema)
        RETURN properties(s) AS props
        ORDER BY s.layer, s.pack_key
        """
    )
    out = []
    for r in rows:
        p = dict(r["props"])
        try:
            p["governance"] = json.loads(p.get("governance_json") or "{}")
        except Exception:
            p["governance"] = {}
        out.append(p)
    return out


def get_allowed_labels_for_layer(layer: str) -> set[str]:
    rows = _run_read(
        "MATCH (s:LtmSchema {layer: $layer, enabled: true}) RETURN s.allowed_labels AS lbs",
        {"layer": layer},
    )
    res: set[str] = set()
    for r in rows:
        for lb in (r.get("lbs") or []):
            res.add(str(lb))
    return res


def get_all_allowed_rels() -> set[str]:
    rows = _run_read("MATCH (s:LtmSchema {enabled: true}) RETURN s.allowed_rels AS rels")
    res: set[str] = {"RELATES_TO", "ANCHORED_TO"}
    for r in rows:
        for rel in (r.get("rels") or []):
            res.add(str(rel))
    return res


# ─────────────────────────────────────────────────────────────
# 实体节点 CRUD & 版本演化
# ─────────────────────────────────────────────────────────────

def get_node_by_id(node_id: str) -> dict[str, Any] | None:
    rows = _run_read(
        "MATCH (n:LtmNode {node_id: $node_id}) RETURN properties(n) AS props, labels(n) AS lbs LIMIT 1",
        {"node_id": node_id},
    )
    if not rows:
        return None
    return _clean_node_dict(rows[0]["props"], rows[0]["lbs"])


def get_self_subject_id() -> str:
    """返回当前图谱中 Self 节点的 node_id（作为默认主体 ID），未找到时回退 per_self。"""
    try:
        rows = _run_read(
            """
            MATCH (n:EntityNode)
            WHERE n.entity_type = 'Self' OR 'Self' IN labels(n)
            RETURN n.node_id AS nid
            ORDER BY n.created_at ASC
            LIMIT 1
            """
        )
        if rows and rows[0].get("nid"):
            return str(rows[0]["nid"])
    except Exception:
        pass
    return "per_self"


def upsert_entity(
    *,
    node_id: str | None = None,
    layer: str,
    scope_id: str,
    entity_type: str,
    canonical_name: str,
    aliases: list[str] | None = None,
    summary_md: str = "",
    attributes: dict[str, Any] | None = None,
    validity: str = "ACTIVE",
    rigidity: str = "SOFT",
    status: str = "IN_PROGRESS",
    confidence: float = 0.85,
    source_session_id: str = "",
    embedding: list[float] | None = None,
    proposed_type: str = "",
    subject_id: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    nid = node_id or new_node_id(layer[:3])
    safe_label = _safe_ident(entity_type, "CandidateEntity")
    now = _now_ts()
    before = get_node_by_id(nid) if node_id else None

    resolved_subject = str(subject_id or "").strip()
    if not resolved_subject:
        if safe_label in ("Self", "Person"):
            resolved_subject = nid
        elif before and before.get("subject_id"):
            resolved_subject = str(before["subject_id"])
        else:
            resolved_subject = get_self_subject_id()

    old_label = ""
    if before:
        prev_et = str(before.get("entity_type") or "").strip()
        if prev_et and prev_et != safe_label and prev_et not in ("LtmNode", "EntityNode"):
            old_label = _safe_ident(prev_et, "")

    clean_aliases = []
    seen = {canonical_name.strip().lower()}
    for a in (aliases or []):
        s = str(a or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            clean_aliases.append(s)
    if before and before.get("aliases"):
        for a in before["aliases"]:
            s = str(a or "").strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                clean_aliases.append(s)

    aliases_text = " ".join([canonical_name] + clean_aliases)
    attrs_json = json.dumps(attributes or {}, ensure_ascii=False)

    remove_clause = f"REMOVE n:`{old_label}`\n" if old_label else ""
    cypher = f"""
    MERGE (n:LtmNode:EntityNode {{node_id: $node_id}})
    {remove_clause}SET n:`{safe_label}`,
        n.layer = $layer,
        n.scope_id = $scope_id,
        n.subject_id = $subject_id,
        n.entity_type = $entity_type,
        n.canonical_name = $canonical_name,
        n.aliases = $aliases,
        n.aliases_text = $aliases_text,
        n.summary_md = $summary_md,
        n.attributes_json = $attributes_json,
        n.validity = $validity,
        n.rigidity = $rigidity,
        n.status = $status,
        n.confidence = $confidence,
        n.source_session_id = $source_session_id,
        n.proposed_type = $proposed_type,
        n.hit_count = coalesce(n.hit_count, 0),
        n.created_at = coalesce(n.created_at, $now),
        n.updated_at = $now
    """
    if embedding:
        cypher += ", n.embedding = $embedding"
    cypher += " RETURN properties(n) AS props, labels(n) AS lbs"

    rows = _run_write(
        cypher,
        {
            "node_id": nid,
            "layer": layer,
            "scope_id": scope_id,
            "subject_id": resolved_subject,
            "entity_type": safe_label,
            "canonical_name": canonical_name.strip(),
            "aliases": clean_aliases,
            "aliases_text": aliases_text,
            "summary_md": summary_md.strip(),
            "attributes_json": attrs_json,
            "validity": validity,
            "rigidity": rigidity,
            "status": status,
            "confidence": float(confidence),
            "source_session_id": source_session_id,
            "proposed_type": proposed_type,
            "embedding": embedding,
            "now": now,
        },
    )
    after = _clean_node_dict(rows[0]["props"], rows[0]["lbs"]) if rows else {"node_id": nid}
    write_audit(
        scope_id=scope_id,
        op_type="UPSERT",
        target_node_id=nid,
        before=before,
        after=after,
        reason=f"upsert {safe_label}:{canonical_name}",
        source_session_id=source_session_id,
        actor=actor,
    )
    bump_revision(f"upsert:{nid}")
    return after


def supersede_entity(
    old_node_id: str,
    new_entity_kwargs: dict[str, Any],
    reason: str = "",
    source_session_id: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """创建新版本节点，建立 SUPERSEDES 边，并将旧节点标为 SUPERSEDED。"""
    old_node = get_node_by_id(old_node_id)
    if not old_node:
        raise ValueError(f"旧节点不存在: {old_node_id}")
    new_node = upsert_entity(**new_entity_kwargs, source_session_id=source_session_id, actor=actor)
    now = _now_ts()
    _run_write(
        """
        MATCH (old:LtmNode {node_id: $old_id}), (nw:LtmNode {node_id: $new_id})
        SET old.validity = 'SUPERSEDED',
            old.superseded_by = $new_id,
            old.superseded_reason = $reason,
            old.updated_at = $now
        MERGE (nw)-[r:SUPERSEDES]->(old)
        SET r.validity = 'ACTIVE',
            r.weight = 1.0,
            r.reason = $reason,
            r.evidence_session_id = $sid,
            r.updated_at = $now
        """,
        {
            "old_id": old_node_id,
            "new_id": new_node["node_id"],
            "reason": reason[:300],
            "sid": source_session_id,
            "now": now,
        },
    )
    write_audit(
        scope_id=old_node.get("scope_id", "default"),
        op_type="SUPERSEDE",
        target_node_id=old_node_id,
        before=old_node,
        after={"superseded_by": new_node["node_id"], "validity": "SUPERSEDED"},
        reason=reason,
        source_session_id=source_session_id,
        actor=actor,
    )
    bump_revision(f"supersede:{old_node_id}->{new_node['node_id']}")
    return {"new_node": new_node, "old_node_id": old_node_id}


def create_relation(
    src_id: str,
    rel_type: str,
    dst_id: str,
    weight: float = 1.0,
    reason: str = "",
    proposed_rel: str = "",
    evidence_session_id: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    safe_r = _safe_rel(rel_type, "RELATES_TO")
    now = _now_ts()
    cypher = f"""
    MATCH (a:LtmNode {{node_id: $src_id}}), (b:LtmNode {{node_id: $dst_id}})
    MERGE (a)-[r:`{safe_r}`]->(b)
    SET r.validity = 'ACTIVE',
        r.weight = $weight,
        r.reason = $reason,
        r.proposed_rel = $proposed_rel,
        r.evidence_session_id = $sid,
        r.created_at = coalesce(r.created_at, $now),
        r.updated_at = $now
    RETURN a.node_id AS src_id, type(r) AS rel_type, b.node_id AS dst_id, r.weight AS weight
    """
    rows = _run_write(
        cypher,
        {
            "src_id": src_id,
            "dst_id": dst_id,
            "weight": float(weight),
            "reason": reason[:300],
            "proposed_rel": proposed_rel,
            "sid": evidence_session_id,
            "now": now,
        },
    )
    if not rows:
        raise ValueError(f"创建关系失败，起止节点不存在: {src_id} -> {dst_id}")
    bump_revision(f"link:{src_id}-{safe_r}->{dst_id}")
    return rows[0]


def delete_relation(src_id: str, rel_type: str, dst_id: str, actor: str = "user") -> bool:
    safe_r = _safe_rel(rel_type, "RELATES_TO")
    rows = _run_write(
        f"MATCH (a:LtmNode {{node_id: $src_id}})-[r:{safe_r}]->(b:LtmNode {{node_id: $dst_id}}) DELETE r RETURN count(r) AS cnt",
        {"src_id": src_id, "dst_id": dst_id},
    )
    deleted = bool(rows and rows[0]["cnt"] > 0)
    if deleted:
        write_audit("default", "DELETE_LINK", f"{src_id}-{safe_r}->{dst_id}", actor=actor)
        bump_revision(f"unlink:{src_id}-{safe_r}->{dst_id}")
    return deleted


def update_node_validity(node_id: str, validity: str, reason: str = "", actor: str = "user") -> dict[str, Any] | None:
    before = get_node_by_id(node_id)
    if not before:
        return None
    now = _now_ts()
    rows = _run_write(
        """
        MATCH (n:LtmNode {node_id: $nid})
        SET n.validity = $val, n.status = CASE WHEN 'Experience' IN labels(n) THEN $val ELSE n.status END, n.updated_at = $now
        RETURN properties(n) AS props, labels(n) AS lbs
        """,
        {"nid": node_id, "val": validity, "now": now},
    )
    after = _clean_node_dict(rows[0]["props"], rows[0]["lbs"]) if rows else None
    write_audit(
        scope_id=before.get("scope_id", "default"),
        op_type="VALIDITY_CHANGE",
        target_node_id=node_id,
        before=before,
        after=after,
        reason=reason,
        actor=actor,
    )
    bump_revision(f"validity:{node_id}={validity}")
    return after


def hard_delete_node(node_id: str, reason: str = "", actor: str = "user") -> bool:
    before = get_node_by_id(node_id)
    if not before:
        return False
    _run_write("MATCH (n:LtmNode {node_id: $nid}) DETACH DELETE n", {"nid": node_id})
    write_audit(
        scope_id=before.get("scope_id", "default"),
        op_type="DELETE",
        target_node_id=node_id,
        before=before,
        after={},
        reason=reason,
        actor=actor,
    )
    bump_revision(f"delete:{node_id}")
    return True


def merge_entities(source_id: str, target_id: str, actor: str = "user") -> dict[str, Any]:
    """合并重复实体：融合别名与宽载荷，重连全部关系边与经验锚点，归档/删除源节点。"""
    src = get_node_by_id(source_id)
    dst = get_node_by_id(target_id)
    if not src or not dst:
        raise ValueError("源节点或目标节点不存在")
    if source_id == target_id:
        raise ValueError("不能合并同一个节点")

    merged_aliases = list(dst.get("aliases") or [])
    for cand in [src.get("canonical_name", "")] + list(src.get("aliases") or []):
        if cand and cand != dst.get("canonical_name") and cand not in merged_aliases:
            merged_aliases.append(cand)

    dst_sum = (dst.get("summary_md") or "").strip()
    src_sum = (src.get("summary_md") or "").strip()
    merged_summary = dst_sum if (not src_sum or src_sum in dst_sum) else f"{dst_sum}\n\n【合并自 {src.get('canonical_name')}】\n{src_sum}".strip()

    now = _now_ts()
    # 迁移出边与入边（APOC 优先，否则用标准 Cypher 迁移常见关系）
    try:
        _run_write(
            """
            MATCH (s:LtmNode {node_id: $src_id}), (t:LtmNode {node_id: $dst_id})
            CALL apoc.refactor.mergeNodes([t, s], {properties: 'discard', mergeRels: true}) YIELD node
            SET node.aliases = $aliases,
                node.aliases_text = $aliases_text,
                node.summary_md = $summary_md,
                node.updated_at = $now
            RETURN node.node_id AS nid
            """,
            {
                "src_id": source_id,
                "dst_id": target_id,
                "aliases": merged_aliases,
                "aliases_text": " ".join([dst.get("canonical_name", "")] + merged_aliases),
                "summary_md": merged_summary,
                "now": now,
            },
        )
    except Exception:
        # 非 APOC 回退：迁移锚点并软归档源节点
        _run_write(
            """
            MATCH (s:LtmNode {node_id: $src_id}), (t:LtmNode {node_id: $dst_id})
            SET t.aliases = $aliases,
                t.aliases_text = $aliases_text,
                t.summary_md = $summary_md,
                t.updated_at = $now,
                s.validity = 'ARCHIVED',
                s.merged_into = $dst_id,
                s.updated_at = $now
            WITH s, t
            OPTIONAL MATCH (exp:Experience)-[a:ANCHORED_TO]->(s)
            FOREACH (_ IN CASE WHEN exp IS NOT NULL THEN [1] ELSE [] END |
                MERGE (exp)-[na:ANCHORED_TO]->(t)
                SET na.role = coalesce(a.role, 'CONTEXT')
                DELETE a
            )
            """,
            {
                "src_id": source_id,
                "dst_id": target_id,
                "aliases": merged_aliases,
                "aliases_text": " ".join([dst.get("canonical_name", "")] + merged_aliases),
                "summary_md": merged_summary,
                "now": now,
            },
        )

    after = get_node_by_id(target_id)
    write_audit(
        scope_id=dst.get("scope_id", "default"),
        op_type="MERGE",
        target_node_id=target_id,
        before={"source": src, "target": dst},
        after=after,
        reason=f"merge {source_id} -> {target_id}",
        actor=actor,
    )
    bump_revision(f"merge:{source_id}->{target_id}")
    return after or {"node_id": target_id}


# ─────────────────────────────────────────────────────────────
# 经验记忆卡 CRUD & 锚点挂载
# ─────────────────────────────────────────────────────────────

def upsert_experience(
    *,
    node_id: str | None = None,
    scope_id: str,
    title: str,
    trigger_when: str,
    action_do: str,
    reason_why: str = "",
    boundary: str = "",
    evidence_cases: list[dict[str, Any]] | None = None,
    verified_count: int = 1,
    status: str = "ACTIVE",
    confidence: float = 0.85,
    anchor_ids: list[str] | None = None,
    embedding: list[float] | None = None,
    source_session_id: str = "",
    subject_id: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    nid = node_id or new_node_id("exp")
    now = _now_ts()
    before = get_node_by_id(nid) if node_id else None

    resolved_subject = str(subject_id or "").strip()
    if not resolved_subject and before and before.get("subject_id"):
        resolved_subject = str(before["subject_id"])
    if not resolved_subject and anchor_ids:
        first_anchor = get_node_by_id(anchor_ids[0])
        if first_anchor and first_anchor.get("subject_id"):
            resolved_subject = str(first_anchor["subject_id"])
    if not resolved_subject:
        resolved_subject = get_self_subject_id()

    ev_list = list(evidence_cases or [])
    if before and before.get("evidence_cases"):
        existing_briefs = {str(x.get("brief", "")) for x in ev_list}
        for old_ev in before["evidence_cases"]:
            if str(old_ev.get("brief", "")) not in existing_briefs:
                ev_list.append(old_ev)

    cypher = """
    MERGE (e:LtmNode:Experience {node_id: $node_id})
    SET e.layer = 'experience',
        e.scope_id = $scope_id,
        e.subject_id = $subject_id,
        e.entity_type = 'Experience',
        e.canonical_name = $title,
        e.title = $title,
        e.trigger_when = $trigger_when,
        e.action_do = $action_do,
        e.reason_why = $reason_why,
        e.boundary = $boundary,
        e.evidence_cases_json = $evidence_cases_json,
        e.verified_count = $verified_count,
        e.status = $status,
        e.validity = $status,
        e.rigidity = 'SOFT',
        e.confidence = $confidence,
        e.source_session_id = $source_session_id,
        e.summary_md = $summary_md,
        e.hit_count = coalesce(e.hit_count, 0),
        e.created_at = coalesce(e.created_at, $now),
        e.updated_at = $now
    """
    if embedding:
        cypher += ", e.embedding = $embedding"
    cypher += " RETURN properties(e) AS props, labels(e) AS lbs"

    summary_md = f"When: {trigger_when}\nDo: {action_do}" + (f"\nWhy: {reason_why}" if reason_why else "")
    rows = _run_write(
        cypher,
        {
            "node_id": nid,
            "scope_id": scope_id,
            "subject_id": resolved_subject,
            "title": title.strip(),
            "trigger_when": trigger_when.strip(),
            "action_do": action_do.strip(),
            "reason_why": reason_why.strip(),
            "boundary": boundary.strip(),
            "evidence_cases_json": json.dumps(ev_list, ensure_ascii=False),
            "verified_count": int(verified_count),
            "status": status,
            "confidence": float(confidence),
            "source_session_id": source_session_id,
            "summary_md": summary_md,
            "embedding": embedding,
            "now": now,
        },
    )

    if anchor_ids is not None:
        _run_write(
            "MATCH (e:Experience {node_id: $nid})-[r:ANCHORED_TO]->() DELETE r",
            {"nid": nid},
        )
        for idx, aid in enumerate(anchor_ids):
            role = "PRIMARY" if idx == 0 else "CONTEXT"
            _run_write(
                """
                MATCH (e:Experience {node_id: $nid}), (t:EntityNode {node_id: $aid})
                MERGE (e)-[r:ANCHORED_TO]->(t)
                SET r.role = $role, r.validity = 'ACTIVE', r.weight = 1.0, r.updated_at = $now
                """,
                {"nid": nid, "aid": aid, "role": role, "now": now},
            )

    after = _clean_node_dict(rows[0]["props"], rows[0]["lbs"]) if rows else {"node_id": nid}
    after["anchor_ids"] = list(anchor_ids or [])
    write_audit(
        scope_id=scope_id,
        op_type="UPSERT_EXPERIENCE",
        target_node_id=nid,
        before=before,
        after=after,
        reason=f"experience {title}",
        source_session_id=source_session_id,
        actor=actor,
    )
    bump_revision(f"exp:{nid}")
    return after


def verify_experience(exp_id: str, session_id: str = "", brief: str = "", actor: str = "system") -> dict[str, Any]:
    exp = get_node_by_id(exp_id)
    if not exp:
        raise ValueError(f"经验卡不存在: {exp_id}")
    ev = list(exp.get("evidence_cases") or [])
    if brief:
        ev.append({"session_id": session_id, "ts": _now_ts(), "brief": brief})
    new_cnt = int(exp.get("verified_count") or 1) + 1
    now = _now_ts()
    rows = _run_write(
        """
        MATCH (e:Experience {node_id: $nid})
        SET e.verified_count = $cnt,
            e.evidence_cases_json = $ev_json,
            e.confidence = CASE WHEN e.confidence + 0.05 > 1.0 THEN 1.0 ELSE e.confidence + 0.05 END,
            e.updated_at = $now
        RETURN properties(e) AS props, labels(e) AS lbs
        """,
        {"nid": exp_id, "cnt": new_cnt, "ev_json": json.dumps(ev, ensure_ascii=False), "now": now},
    )
    bump_revision(f"verify_exp:{exp_id}")
    return _clean_node_dict(rows[0]["props"], rows[0]["lbs"]) if rows else exp


# ─────────────────────────────────────────────────────────────
# 4 套预编译安全 Cypher 模板 & 向量/全文召回
# ─────────────────────────────────────────────────────────────

def resolve_entity_by_alias(name_or_id: str, allowed_scopes: list[str]) -> dict[str, Any] | None:
    q = str(name_or_id or "").strip()
    if not q:
        return None
    rows = _run_read(
        """
        MATCH (n:EntityNode)
        WHERE n.validity = 'ACTIVE'
          AND (size($scopes) = 0 OR n.scope_id IN $scopes)
          AND (
            n.node_id = $q
            OR toLower(n.canonical_name) = toLower($q)
            OR ANY(a IN coalesce(n.aliases, []) WHERE toLower(a) = toLower($q))
          )
        RETURN properties(n) AS props, labels(n) AS lbs
        ORDER BY n.hit_count DESC
        LIMIT 1
        """,
        {"q": q, "scopes": allowed_scopes},
    )
    if not rows:
        return None
    return _clean_node_dict(rows[0]["props"], rows[0]["lbs"])


def search_entities_vector(
    query_embedding: list[float],
    allowed_scopes: list[str],
    layer: str | None = None,
    entity_type: str | None = None,
    top_k: int = 8,
    min_score: float = 0.25,
) -> list[dict[str, Any]]:
    if not query_embedding:
        return []
    expanded_k = max(top_k * 4, 20)
    rows = _run_read(
        """
        CALL db.index.vector.queryNodes('ltm_entity_vec_idx', $k, $vec)
        YIELD node AS n, score
        WHERE n.validity = 'ACTIVE'
          AND score >= $min_score
          AND (size($scopes) = 0 OR n.scope_id IN $scopes)
          AND ($layer IS NULL OR n.layer = $layer)
          AND ($etype IS NULL OR n.entity_type = $etype)
        RETURN properties(n) AS props, labels(n) AS lbs, score
        ORDER BY score DESC
        LIMIT $limit
        """,
        {
            "k": expanded_k,
            "vec": query_embedding,
            "min_score": float(min_score),
            "scopes": allowed_scopes,
            "layer": layer,
            "etype": entity_type,
            "limit": int(top_k),
        },
    )
    out = []
    for r in rows:
        d = _clean_node_dict(r["props"], r["lbs"])
        d["score"] = float(r["score"])
        out.append(d)
    return out


def search_entities_fulltext(query_text: str, allowed_scopes: list[str], top_k: int = 8) -> list[dict[str, Any]]:
    q = re.sub(r'[+\-&|!(){}\[\]^"~*?:\\/]', " ", str(query_text or "")).strip()
    if not q:
        return []
    try:
        rows = _run_read(
            """
            CALL db.index.fulltext.queryNodes('ltm_entity_fulltext_idx', $q)
            YIELD node AS n, score
            WHERE n.validity = 'ACTIVE'
              AND (size($scopes) = 0 OR n.scope_id IN $scopes)
            RETURN properties(n) AS props, labels(n) AS lbs, score
            ORDER BY score DESC
            LIMIT $limit
            """,
            {"q": q, "scopes": allowed_scopes, "limit": int(top_k)},
        )
        out = []
        for r in rows:
            d = _clean_node_dict(r["props"], r["lbs"])
            d["score"] = float(r["score"])
            out.append(d)
        return out
    except Exception:
        return []


def query_entity_neighborhood(
    seed_ids: list[str],
    allowed_scopes: list[str],
    max_hops: int = 2,
    include_superseded: bool = False,
) -> dict[str, Any]:
    """模板 1：单/多实体 1~2 跳免索引邻接扩散 + 跨层交集经验卡摘取。"""
    hops = max(1, min(int(max_hops or 2), 2))
    valid_list = ["ACTIVE", "SUPERSEDED"] if include_superseded else ["ACTIVE"]
    # 刷新命中计数
    _run_write(
        "MATCH (n:EntityNode) WHERE n.node_id IN $ids SET n.hit_count = coalesce(n.hit_count, 0) + 1",
        {"ids": seed_ids},
    )
    rel_rows = _run_read(
        f"""
        MATCH (seed:EntityNode)
        WHERE seed.node_id IN $seed_ids AND seed.validity IN $valid_list
        OPTIONAL MATCH p = (seed)-[r*1..{hops}]-(nbr:EntityNode)
        WHERE ALL(n IN nodes(p) WHERE n.validity IN $valid_list AND (size($scopes) = 0 OR n.scope_id IN $scopes))
          AND ALL(rel IN relationships(p) WHERE coalesce(rel.validity, 'ACTIVE') = 'ACTIVE'
                  AND ($inc_sup OR type(rel) <> 'SUPERSEDES'))
        WITH seed,
             [n IN nodes(p) | {{props: properties(n), lbs: labels(n)}}] AS p_nodes,
             [rel IN relationships(p) | {{
                 src: startNode(rel).node_id,
                 dst: endNode(rel).node_id,
                 rel_type: type(rel),
                 weight: coalesce(rel.weight, 1.0),
                 reason: coalesce(rel.reason, '')
             }}] AS p_rels
        RETURN properties(seed) AS seed_props, labels(seed) AS seed_lbs, p_nodes, p_rels
        LIMIT 50
        """,
        {
            "seed_ids": seed_ids,
            "valid_list": valid_list,
            "scopes": allowed_scopes,
            "inc_sup": bool(include_superseded),
        },
    )

    nodes_map: dict[str, dict[str, Any]] = {}
    edges_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rel_rows:
        sp = _clean_node_dict(row["seed_props"], row["seed_lbs"])
        nodes_map[sp["node_id"]] = sp
        for pn in (row.get("p_nodes") or []):
            if pn and pn.get("props"):
                nd = _clean_node_dict(pn["props"], pn.get("lbs"))
                nodes_map[nd["node_id"]] = nd
        for pr in (row.get("p_rels") or []):
            if pr and pr.get("src") and pr.get("dst"):
                key = (pr["src"], pr["rel_type"], pr["dst"])
                edges_map[key] = pr

    # 同步摘取钉在命中实体（含 1 跳扩展核心节点）上的经验卡，交集优先
    anchor_search_ids = list(set(seed_ids) | set(list(nodes_map.keys())[:15]))
    exp_rows = _run_read(
        """
        MATCH (exp:Experience)-[:ANCHORED_TO]->(e:EntityNode)
        WHERE e.node_id IN $anchor_ids
          AND exp.status = 'ACTIVE'
          AND (size($scopes) = 0 OR exp.scope_id IN $scopes)
        WITH exp,
             collect(DISTINCT e.canonical_name) AS hit_anchors,
             collect(DISTINCT e.node_id) AS hit_anchor_ids,
             sum(CASE WHEN e.node_id IN $seed_ids THEN 2 ELSE 1 END) AS anchor_score
        ORDER BY anchor_score DESC, exp.verified_count DESC
        RETURN properties(exp) AS props, labels(exp) AS lbs, hit_anchors, hit_anchor_ids, anchor_score
        LIMIT 8
        """,
        {"anchor_ids": anchor_search_ids, "seed_ids": seed_ids, "scopes": allowed_scopes},
    )
    experiences = []
    for r in exp_rows:
        ex = _clean_node_dict(r["props"], r["lbs"])
        ex["hit_anchors"] = r["hit_anchors"]
        ex["hit_anchor_ids"] = r["hit_anchor_ids"]
        ex["anchor_score"] = int(r["anchor_score"])
        experiences.append(ex)

    return {
        "nodes": list(nodes_map.values())[:20],
        "edges": list(edges_map.values())[:40],
        "experiences": experiences,
    }


def query_bridge_entities(
    src_id: str,
    dst_id: str,
    allowed_scopes: list[str],
    max_hops: int = 3,
) -> dict[str, Any]:
    """模板 2：双起点最短路径桥接（Neo4j 双向 BFS，硬上限 ≤ 3 跳）。"""
    hops = max(1, min(int(max_hops or 3), 3))
    rows = _run_read(
        f"""
        MATCH (a:EntityNode {{node_id: $src_id}}), (b:EntityNode {{node_id: $dst_id}})
        MATCH p = shortestPath((a)-[r*1..{hops}]-(b))
        WHERE ALL(n IN nodes(p) WHERE n.validity = 'ACTIVE' AND (size($scopes) = 0 OR n.scope_id IN $scopes))
        RETURN [n IN nodes(p) | {{props: properties(n), lbs: labels(n)}}] AS p_nodes,
               [rel IN relationships(p) | {{
                   src: startNode(rel).node_id,
                   dst: endNode(rel).node_id,
                   rel_type: type(rel),
                   weight: coalesce(rel.weight, 1.0),
                   reason: coalesce(rel.reason, '')
               }}] AS p_rels
        LIMIT 5
        """,
        {"src_id": src_id, "dst_id": dst_id, "scopes": allowed_scopes},
    )
    nodes_map: dict[str, dict[str, Any]] = {}
    edges_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        for pn in (row.get("p_nodes") or []):
            nd = _clean_node_dict(pn["props"], pn.get("lbs"))
            nodes_map[nd["node_id"]] = nd
        for pr in (row.get("p_rels") or []):
            edges_map[(pr["src"], pr["rel_type"], pr["dst"])] = pr

    # 额外查找同时锚定 src_id 与 dst_id 的交集经验卡
    exp_rows = _run_read(
        """
        MATCH (exp:Experience)-[:ANCHORED_TO]->(e:EntityNode)
        WHERE e.node_id IN [$src_id, $dst_id] AND exp.status = 'ACTIVE'
        WITH exp, collect(DISTINCT e.canonical_name) AS hit_anchors, count(DISTINCT e) AS cnt
        ORDER BY cnt DESC, exp.verified_count DESC
        RETURN properties(exp) AS props, labels(exp) AS lbs, hit_anchors, cnt
        LIMIT 6
        """,
        {"src_id": src_id, "dst_id": dst_id},
    )
    experiences = []
    for r in exp_rows:
        ex = _clean_node_dict(r["props"], r["lbs"])
        ex["hit_anchors"] = r["hit_anchors"]
        ex["anchor_score"] = int(r["cnt"]) * 2
        experiences.append(ex)

    return {
        "nodes": list(nodes_map.values()),
        "edges": list(edges_map.values()),
        "experiences": experiences,
    }


def query_domain_hierarchy(
    seed_id: str,
    allowed_scopes: list[str],
    max_hops: int = 4,
) -> dict[str, Any]:
    """模板 3：垂直继承与行业规则溯源（硬上限 ≤ 4 跳）。"""
    hops = max(1, min(int(max_hops or 4), 4))
    rows = _run_read(
        f"""
        MATCH (seed:EntityNode {{node_id: $seed_id}})
        OPTIONAL MATCH p = (seed)-[:EXTENDS|SPECIALIZES|IS_A|IN_DOMAIN|CONSTRAINED_BY*1..{hops}]->(anc:EntityNode)
        WHERE ALL(n IN nodes(p) WHERE n.validity = 'ACTIVE' AND (size($scopes) = 0 OR n.scope_id IN $scopes))
        WITH seed, p, anc
        OPTIONAL MATCH (rule:EntityNode)-[rr:GOVERNS|CONSTRAINED_BY]-(anc)
        WHERE rule.validity = 'ACTIVE' AND (size($scopes) = 0 OR rule.scope_id IN $scopes)
        RETURN properties(seed) AS seed_props, labels(seed) AS seed_lbs,
               [n IN nodes(p) | {{props: properties(n), lbs: labels(n)}}] AS p_nodes,
               [rel IN relationships(p) | {{
                   src: startNode(rel).node_id,
                   dst: endNode(rel).node_id,
                   rel_type: type(rel),
                   weight: coalesce(rel.weight, 1.0),
                   reason: coalesce(rel.reason, '')
               }}] AS p_rels,
               collect(DISTINCT CASE WHEN rule IS NOT NULL THEN {{props: properties(rule), lbs: labels(rule)}} END) AS rules
        LIMIT 20
        """,
        {"seed_id": seed_id, "scopes": allowed_scopes},
    )
    nodes_map: dict[str, dict[str, Any]] = {}
    edges_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        sp = _clean_node_dict(row["seed_props"], row["seed_lbs"])
        nodes_map[sp["node_id"]] = sp
        for pn in (row.get("p_nodes") or []):
            if pn and pn.get("props"):
                nd = _clean_node_dict(pn["props"], pn.get("lbs"))
                nodes_map[nd["node_id"]] = nd
        for pr in (row.get("p_rels") or []):
            if pr and pr.get("src") and pr.get("dst"):
                edges_map[(pr["src"], pr["rel_type"], pr["dst"])] = pr
        for rn in (row.get("rules") or []):
            if rn and rn.get("props"):
                nd = _clean_node_dict(rn["props"], rn.get("lbs"))
                nodes_map[nd["node_id"]] = nd
    return {"nodes": list(nodes_map.values()), "edges": list(edges_map.values()), "experiences": []}


def query_experience_vector(
    query_embedding: list[float],
    allowed_scopes: list[str],
    top_k: int = 8,
    min_score: float = 0.25,
) -> list[dict[str, Any]]:
    """模板 4：单条 Cypher 完成经验卡 HNSW 向量召回 + ANCHORED_TO 本体坐标回查。"""
    if not query_embedding:
        return []
    expanded_k = max(top_k * 4, 24)
    rows = _run_read(
        """
        CALL db.index.vector.queryNodes('ltm_experience_vec_idx', $k, $vec)
        YIELD node AS exp, score
        WHERE exp.status = 'ACTIVE'
          AND score >= $min_score
          AND (size($scopes) = 0 OR exp.scope_id IN $scopes)
        OPTIONAL MATCH (exp)-[:ANCHORED_TO]->(anchor:EntityNode)
        WHERE anchor.validity = 'ACTIVE'
        RETURN properties(exp) AS props, labels(exp) AS lbs, score,
               collect(DISTINCT anchor.canonical_name) AS hit_anchors,
               collect(DISTINCT anchor.node_id) AS hit_anchor_ids
        ORDER BY score DESC
        LIMIT $limit
        """,
        {
            "k": expanded_k,
            "vec": query_embedding,
            "min_score": float(min_score),
            "scopes": allowed_scopes,
            "limit": int(top_k),
        },
    )
    out = []
    for r in rows:
        ex = _clean_node_dict(r["props"], r["lbs"])
        ex["score"] = float(r["score"])
        ex["hit_anchors"] = [x for x in (r["hit_anchors"] or []) if x]
        ex["hit_anchor_ids"] = [x for x in (r["hit_anchor_ids"] or []) if x]
        out.append(ex)
    return out


# ─────────────────────────────────────────────────────────────
# Zone B 常驻红线与导航目录
# ─────────────────────────────────────────────────────────────

def get_zone_b_directory(allowed_scopes: list[str]) -> dict[str, Any]:
    hard_rows = _run_read(
        """
        MATCH (n:EntityNode)
        WHERE n.validity = 'ACTIVE'
          AND n.rigidity = 'HARD'
          AND (size($scopes) = 0 OR n.scope_id IN $scopes)
        RETURN properties(n) AS props, labels(n) AS lbs
        ORDER BY n.layer, n.updated_at DESC
        LIMIT 12
        """,
        {"scopes": allowed_scopes},
    )
    person_rows = _run_read(
        """
        MATCH (n:EntityNode)
        WHERE n.layer = 'person' AND n.validity = 'ACTIVE'
          AND (size($scopes) = 0 OR n.scope_id IN $scopes)
        RETURN n.node_id AS node_id, n.canonical_name AS name, n.entity_type AS type, coalesce(n.hit_count, 0) AS hits
        ORDER BY hits DESC, n.updated_at DESC
        LIMIT 12
        """,
        {"scopes": allowed_scopes},
    )
    biz_rows = _run_read(
        """
        MATCH (n:EntityNode)
        WHERE n.layer = 'business' AND n.validity = 'ACTIVE'
          AND n.entity_type IN ['Project', 'BusinessLine', 'BusinessRule', 'BusinessSystem', 'Commitment']
          AND (size($scopes) = 0 OR n.scope_id IN $scopes)
        RETURN n.node_id AS node_id, n.canonical_name AS name, n.entity_type AS type, coalesce(n.status, '') AS status
        ORDER BY n.updated_at DESC
        LIMIT 12
        """,
        {"scopes": allowed_scopes},
    )
    domain_rows = _run_read(
        """
        MATCH (s:LtmSchema {layer: 'domain', enabled: true})
        RETURN s.pack_key AS pack_key, s.title AS title
        """
    )
    return {
        "hard_rules": [_clean_node_dict(r["props"], r["lbs"]) for r in hard_rows],
        "persons": person_rows,
        "business": biz_rows,
        "domains": domain_rows,
    }


# ─────────────────────────────────────────────────────────────
# 本体自我生长（蓄水池 Proposal + 转正升级 + 瘦身修剪）
# ─────────────────────────────────────────────────────────────

def record_schema_proposal(
    *,
    layer: str,
    kind: str,
    proposed_name: str,
    description: str,
    session_id: str,
    sample_node_id: str = "",
    risk_level: str = "L2",
    embedding: list[float] | None = None,
) -> dict[str, Any]:
    """记录或累加候选本体拓展提议（进入蓄水池孵化）。"""
    safe_name = _safe_ident(proposed_name) if kind == "NODE_LABEL" else _safe_rel(proposed_name)
    now = _now_ts()
    existing = _run_read(
        """
        MATCH (p:SchemaProposal {layer: $layer, kind: $kind, proposed_name: $name})
        RETURN properties(p) AS props LIMIT 1
        """,
        {"layer": layer, "kind": kind, "name": safe_name},
    )
    if existing:
        cur = existing[0]["props"]
        sessions = list(cur.get("hit_sessions") or [])
        if session_id and session_id not in sessions:
            sessions.append(session_id)
        samples = list(cur.get("sample_node_ids") or [])
        if sample_node_id and sample_node_id not in samples:
            samples.append(sample_node_id)
        cnt = int(cur.get("instance_count") or 0) + 1
        rows = _run_write(
            """
            MATCH (p:SchemaProposal {proposal_id: $pid})
            SET p.hit_sessions = $sessions,
                p.instance_count = $cnt,
                p.sample_node_ids = $samples,
                p.description = CASE WHEN size($desc) > size(coalesce(p.description, '')) THEN $desc ELSE p.description END,
                p.updated_at = $now
            RETURN properties(p) AS props
            """,
            {
                "pid": cur["proposal_id"],
                "sessions": sessions,
                "cnt": cnt,
                "samples": samples[:20],
                "desc": description,
                "now": now,
            },
        )
        bump_revision(f"proposal_hit:{safe_name}")
        return _clean_node_dict(rows[0]["props"])

    pid = new_node_id("prop")
    rows = _run_write(
        """
        CREATE (p:SchemaProposal {
            proposal_id: $pid,
            layer: $layer,
            kind: $kind,
            proposed_name: $name,
            description: $desc,
            hit_sessions: $sessions,
            instance_count: 1,
            sample_node_ids: $samples,
            risk_level: $risk,
            status: 'INCUBATING',
            guardrail_notes: '',
            embedding: $embedding,
            created_at: $now,
            updated_at: $now
        })
        RETURN properties(p) AS props
        """,
        {
            "pid": pid,
            "layer": layer,
            "kind": kind,
            "name": safe_name,
            "desc": description,
            "sessions": [session_id] if session_id else [],
            "samples": [sample_node_id] if sample_node_id else [],
            "risk": risk_level,
            "embedding": embedding or [],
            "now": now,
        },
    )
    bump_revision(f"proposal_new:{safe_name}")
    return _clean_node_dict(rows[0]["props"])


def update_proposal_status(proposal_id: str, status: str, guardrail_notes: str = "") -> dict[str, Any] | None:
    now = _now_ts()
    rows = _run_write(
        """
        MATCH (p:SchemaProposal {proposal_id: $pid})
        SET p.status = $status, p.guardrail_notes = $notes, p.updated_at = $now
        RETURN properties(p) AS props
        """,
        {"pid": proposal_id, "status": status, "notes": guardrail_notes[:500], "now": now},
    )
    bump_revision(f"proposal_status:{proposal_id}={status}")
    return _clean_node_dict(rows[0]["props"]) if rows else None


def list_schema_proposals(status: str | None = None) -> list[dict[str, Any]]:
    rows = _run_read(
        """
        MATCH (p:SchemaProposal)
        WHERE $status IS NULL OR p.status = $status
        RETURN properties(p) AS props
        ORDER BY p.updated_at DESC
        """,
        {"status": status},
    )
    return [_clean_node_dict(r["props"]) for r in rows]


def approve_schema_proposal(proposal_id: str, actor: str = "user") -> dict[str, Any]:
    """批准本体进化提议：更新 :LtmSchema 白名单，并将蓄水池存量 :CandidateEntity / :RELATES_TO 原子升级。"""
    rows = _run_read("MATCH (p:SchemaProposal {proposal_id: $pid}) RETURN properties(p) AS props", {"pid": proposal_id})
    if not rows:
        raise ValueError(f"提议不存在: {proposal_id}")
    prop = rows[0]["props"]
    layer = prop["layer"]
    kind = prop["kind"]
    name = prop["proposed_name"]
    now = _now_ts()
    upgraded_count = 0

    if kind == "NODE_LABEL":
        layer_fallback = {"person": "PersonTrait", "domain": "DomainConcept", "business": "CustomBusinessEntity"}.get(layer, "CustomEntity")
        safe_lb = _safe_ident(name, fallback=layer_fallback)
        if safe_lb == "CandidateEntity":
            safe_lb = layer_fallback
        _run_write(
            """
            MATCH (s:LtmSchema {layer: $layer, enabled: true})
            SET s.allowed_labels = CASE WHEN $lb IN coalesce(s.allowed_labels, []) THEN s.allowed_labels ELSE coalesce(s.allowed_labels, []) + $lb END,
                s.updated_at = $now
            """,
            {"layer": layer, "lb": safe_lb, "now": now},
        )
        sample_ids = list(prop.get("sample_node_ids") or [])
        # 无缝升级所有匹配该提议（或样本节点列表）的候选节点
        up_rows = _run_write(
            f"""
            MATCH (n:EntityNode)
            WHERE n.proposed_type = $raw_name OR n.proposed_type = $lb OR n.node_id IN $sample_ids
            SET n:`{safe_lb}`, n.entity_type = $lb, n.updated_at = $now
            REMOVE n:CandidateEntity, n.proposed_type
            RETURN count(n) AS cnt
            """,
            {"raw_name": name, "lb": safe_lb, "sample_ids": sample_ids, "now": now},
        )
        upgraded_count = int(up_rows[0]["cnt"]) if up_rows else 0
    elif kind == "REL_TYPE":
        safe_r = _safe_rel(name)
        _run_write(
            """
            MATCH (s:LtmSchema {layer: $layer, enabled: true})
            SET s.allowed_rels = CASE WHEN $rel IN coalesce(s.allowed_rels, []) THEN s.allowed_rels ELSE coalesce(s.allowed_rels, []) + $rel END,
                s.updated_at = $now
            """,
            {"layer": layer, "rel": safe_r, "now": now},
        )
        up_rows = _run_write(
            f"""
            MATCH (a:LtmNode)-[r:RELATES_TO]->(b:LtmNode)
            WHERE r.proposed_rel = $rel
            MERGE (a)-[nr:`{safe_r}`]->(b)
            SET nr.validity = 'ACTIVE', nr.weight = coalesce(r.weight, 1.0), nr.reason = coalesce(r.reason, ''), nr.updated_at = $now
            DELETE r
            RETURN count(nr) AS cnt
            """,
            {"rel": safe_r, "now": now},
        )
        upgraded_count = int(up_rows[0]["cnt"]) if up_rows else 0

    _run_write(
        "MATCH (p:SchemaProposal {proposal_id: $pid}) SET p.status = 'APPROVED', p.upgraded_count = $cnt, p.updated_at = $now",
        {"pid": proposal_id, "cnt": upgraded_count, "now": now},
    )
    write_audit(
        scope_id=f"{layer}:default",
        op_type="SCHEMA_EVOLVE",
        target_node_id=proposal_id,
        before=prop,
        after={"status": "APPROVED", "upgraded_count": upgraded_count, "added": name},
        reason=f"approve {kind}:{name}",
        actor=actor,
    )
    bump_revision(f"evolve:{kind}:{name}")
    return {"proposal_id": proposal_id, "status": "APPROVED", "added": name, "upgraded_count": upgraded_count}


def reject_schema_proposal(proposal_id: str, reason: str = "", actor: str = "user") -> dict[str, Any]:
    now = _now_ts()
    rows = _run_write(
        """
        MATCH (p:SchemaProposal {proposal_id: $pid})
        SET p.status = 'REJECTED', p.guardrail_notes = $reason, p.updated_at = $now
        RETURN properties(p) AS props
        """,
        {"pid": proposal_id, "reason": reason[:300], "now": now},
    )
    if not rows:
        raise ValueError(f"提议不存在: {proposal_id}")
    write_audit("default", "SCHEMA_REJECT", proposal_id, reason=reason, actor=actor)
    bump_revision(f"reject_proposal:{proposal_id}")
    return _clean_node_dict(rows[0]["props"])


def prune_ontology(
    inactive_days: int = 60,
    archive_superseded: bool = True,
    deprecate_cold_labels: bool = True,
    actor: str = "user",
) -> dict[str, Any]:
    """周期性或手动修剪：归档已废弃节点、休眠长期零命中自生长类型，同步写审计日志与版本号。"""
    now = _now_ts()
    cutoff = now - max(1, int(inactive_days)) * 86400
    archived_superseded = 0
    if archive_superseded:
        rows = _run_write(
            """
            MATCH (n:LtmNode)
            WHERE n.validity = 'SUPERSEDED'
            SET n.validity = 'ARCHIVED', n.archived_reason = 'pruned_superseded', n.updated_at = $now
            RETURN count(n) AS cnt
            """,
            {"now": now},
        )
        archived_superseded = int(rows[0]["cnt"]) if rows else 0

    deprecated_labels: list[str] = []
    if deprecate_cold_labels:
        # 仅检查业务层非核心基础标签
        core_biz = {"BusinessLine", "BusinessRule", "BusinessSystem", "Project", "Decision", "Episode", "Commitment", "CandidateEntity"}
        schemas = list_schemas()
        for sc in schemas:
            if sc["layer"] != "business":
                continue
            cur_dep = set(sc.get("deprecated_labels") or [])
            for lb in (sc.get("allowed_labels") or []):
                if lb in core_biz or lb in cur_dep:
                    continue
                cnt_rows = _run_read(
                    "MATCH (n:EntityNode {entity_type: $lb}) WHERE n.validity = 'ACTIVE' AND (coalesce(n.hit_count, 0) > 0 OR n.updated_at > $cutoff) RETURN count(n) AS cnt",
                    {"lb": lb, "cutoff": cutoff},
                )
                if cnt_rows and int(cnt_rows[0]["cnt"]) == 0:
                    cur_dep.add(lb)
                    deprecated_labels.append(lb)
            if deprecated_labels:
                _run_write(
                    "MATCH (s:LtmSchema {pack_key: $pk}) SET s.deprecated_labels = $dep, s.updated_at = $now",
                    {"pk": sc["pack_key"], "dep": sorted(cur_dep), "now": now},
                )

    write_audit(
        scope_id="global",
        op_type="PRUNE",
        target_node_id="ontology",
        after={"archived_superseded": archived_superseded, "deprecated_labels": deprecated_labels},
        reason=f"prune inactive_days={inactive_days}",
        actor=actor,
    )
    bump_revision(f"prune:sup={archived_superseded},dep={len(deprecated_labels)}")
    return {
        "archived_superseded": archived_superseded,
        "deprecated_labels": deprecated_labels,
    }


def list_audit_logs(limit: int = 50) -> list[dict[str, Any]]:
    rows = _run_read(
        """
        MATCH (a:LtmAuditLog)
        RETURN properties(a) AS props
        ORDER BY a.created_at DESC
        LIMIT $limit
        """,
        {"limit": int(limit)},
    )
    return [dict(r["props"]) for r in rows]


# ─────────────────────────────────────────────────────────────
# 多主体（Subject）三层本体列表、无损回填与 3D 图谱全量快照
# ─────────────────────────────────────────────────────────────

def list_subjects(include_archived: bool = False) -> list[dict[str, Any]]:
    """列出所有独立主体（Self + Person）及其三层节点统计（含私有节点与关联投影的共享节点）和与 Self 的直接关系。"""
    validities = ["ACTIVE", "SUPERSEDED"]
    if include_archived:
        validities.append("ARCHIVED")
    self_id = get_self_subject_id()

    root_rows = _run_read(
        """
        MATCH (p:EntityNode)
        WHERE (p.entity_type IN ['Self', 'Person'] OR 'Self' IN labels(p) OR 'Person' IN labels(p))
          AND p.validity IN $validities
        OPTIONAL MATCH (me:EntityNode {node_id: $self_id})-[r]-(p)
        WHERE p.node_id <> $self_id
        RETURN p.node_id AS subject_id,
               p.canonical_name AS canonical_name,
               coalesce(p.aliases, []) AS aliases,
               p.entity_type AS entity_type,
               coalesce(p.summary_md, '') AS summary_md,
               p.validity AS validity,
               collect(DISTINCT type(r)) AS rels_to_self
        """,
        {"validities": validities, "self_id": self_id},
    )

    count_rows = _run_read(
        """
        MATCH (n:LtmNode)
        WHERE n.validity IN $validities
        WITH coalesce(nullIf(n.subject_id, ''), $self_id) AS sid, n.layer AS ly, count(n) AS cnt
        RETURN sid, ly, cnt
        """,
        {"validities": validities, "self_id": self_id},
    )
    counts_by_sub: dict[str, dict[str, int]] = {}
    for cr in count_rows:
        sid = str(cr["sid"])
        ly = str(cr["ly"] or "business")
        counts_by_sub.setdefault(sid, {"person": 0, "business": 0, "domain": 0, "experience": 0})
        counts_by_sub[sid][ly] = counts_by_sub[sid].get(ly, 0) + int(cr["cnt"])

    # 统计每个主体直接关联到的 shared 共享节点数（投影数）
    proj_rows = _run_read(
        """
        MATCH (p:EntityNode)
        WHERE (p.entity_type IN ['Self', 'Person'] OR 'Self' IN labels(p) OR 'Person' IN labels(p))
          AND p.validity IN $validities
        OPTIONAL MATCH (p)-[*1..2]-(sh:LtmNode)
        WHERE sh.subject_id = 'shared' AND sh.validity IN $validities
        RETURN p.node_id AS sid, count(DISTINCT sh) AS proj_cnt
        """,
        {"validities": validities},
    )
    proj_by_sub = {str(r["sid"]): int(r["proj_cnt"] or 0) for r in proj_rows}

    subjects: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for r in root_rows:
        sid = str(r["subject_id"])
        if sid in seen_ids:
            continue
        seen_ids.add(sid)
        lc = counts_by_sub.get(sid, {"person": 0, "business": 0, "domain": 0, "experience": 0})
        total = sum(lc.values())
        is_self = sid == self_id or r.get("entity_type") == "Self"
        rels = [x for x in (r.get("rels_to_self") or []) if x]
        subjects.append(
            {
                "subject_id": sid,
                "canonical_name": r.get("canonical_name") or sid,
                "aliases": r.get("aliases") or [],
                "entity_type": r.get("entity_type") or "Person",
                "is_self": is_self,
                "relation_to_self": "SELF" if is_self else (rels[0] if rels else ""),
                "relations_to_self": rels,
                "summary_md": (r.get("summary_md") or "")[:140],
                "layer_counts": lc,
                "total_nodes": total,
                "projected_shared_count": proj_by_sub.get(sid, 0),
            }
        )

    subjects.sort(key=lambda x: (0 if x["is_self"] else 1, -x["total_nodes"], x["canonical_name"]))
    return subjects


def backfill_subject_ids(actor: str = "system", auto_detect_shared: bool = True) -> dict[str, Any]:
    """幂等无损回填：Self/Person 指向自身；跨人关联的业务/行业/经验/组织节点自动归入 shared 共享公区；其余归属 Self。"""
    self_id = get_self_subject_id()
    now = _now_ts()

    r1 = _run_write(
        """
        MATCH (p:EntityNode)
        WHERE p.entity_type IN ['Self', 'Person'] OR 'Self' IN labels(p) OR 'Person' IN labels(p)
        SET p.subject_id = p.node_id, p.updated_at = $now
        RETURN count(p) AS cnt
        """,
        {"now": now},
    )
    r2 = _run_write(
        """
        MATCH (n:LtmNode)
        WHERE n.subject_id IS NULL OR n.subject_id = ''
        SET n.subject_id = $self_id, n.updated_at = $now
        RETURN count(n) AS cnt
        """,
        {"self_id": self_id, "now": now},
    )

    shared_updated = 0
    if auto_detect_shared:
        # 1) 行业层 (domain) 节点与公司/团队业务层 (business) 被非 Self 人物直接关联的节点 -> 归入 shared 共享公区
        r3 = _run_write(
            """
            MATCH (n:LtmNode)
            WHERE n.layer IN ['domain', 'business', 'experience']
              AND NOT (n.entity_type IN ['Self', 'Person'])
              AND (
                n.layer = 'domain'
                OR EXISTS {
                  MATCH (p:EntityNode)-[]-(n)
                  WHERE p.entity_type = 'Person' AND p.node_id <> $self_id
                }
                OR EXISTS {
                  MATCH (p:EntityNode)-[*1..2]-(n)
                  WHERE p.entity_type = 'Person' AND p.node_id <> $self_id
                    AND n.layer IN ['business', 'experience']
                }
              )
            SET n.subject_id = 'shared', n.updated_at = $now
            RETURN count(n) AS cnt
            """,
            {"self_id": self_id, "now": now},
        )
        shared_updated = int(r3[0]["cnt"]) if r3 else 0

    root_updated = int(r1[0]["cnt"]) if r1 else 0
    default_updated = int(r2[0]["cnt"]) if r2 else 0
    if root_updated or default_updated or shared_updated:
        bump_revision(f"backfill_subject_ids:roots={root_updated},default={default_updated},shared={shared_updated}")
    return {
        "ok": True,
        "self_subject_id": self_id,
        "subject_roots_updated": root_updated,
        "default_nodes_updated": default_updated,
        "shared_nodes_updated": shared_updated,
    }


def get_full_graph(
    allowed_scopes: list[str] | None = None,
    include_superseded: bool = True,
    include_archived: bool = False,
    subject_id: str | None = None,
) -> dict[str, Any]:
    scopes = list(allowed_scopes or [])
    validities = ["ACTIVE"]
    if include_superseded:
        validities.append("SUPERSEDED")
    if include_archived:
        validities.append("ARCHIVED")
    self_id = get_self_subject_id()
    filter_subject = str(subject_id or "").strip()
    if filter_subject.lower() == "all":
        filter_subject = ""

    if not filter_subject:
        node_rows = _run_read(
            """
            MATCH (n:LtmNode)
            WHERE n.validity IN $validities
              AND (size($scopes) = 0 OR n.scope_id IN $scopes)
            RETURN properties(n) AS props, labels(n) AS lbs, false AS is_projected
            ORDER BY n.layer, n.updated_at DESC
            LIMIT 800
            """,
            {"validities": validities, "scopes": scopes},
        )
    else:
        # 单人主体视图：自身私有节点 + 通过关系边关联到的 shared 共享业务/行业/经验投影节点
        own_rows = _run_read(
            """
            MATCH (n:LtmNode)
            WHERE n.validity IN $validities
              AND (size($scopes) = 0 OR n.scope_id IN $scopes)
              AND coalesce(nullIf(n.subject_id, ''), $self_id) = $subject_id
            RETURN properties(n) AS props, labels(n) AS lbs, false AS is_projected
            ORDER BY n.layer, n.updated_at DESC
            LIMIT 500
            """,
            {"validities": validities, "scopes": scopes, "subject_id": filter_subject, "self_id": self_id},
        )
        own_ids = [r["props"].get("node_id") for r in own_rows if r.get("props") and r["props"].get("node_id")]
        proj_rows: list[dict[str, Any]] = []
        if filter_subject != "shared" and own_ids:
            proj_rows = _run_read(
                """
                MATCH (o:LtmNode)-[]-(sh1:LtmNode)
                WHERE o.node_id IN $own_ids
                  AND sh1.subject_id = 'shared'
                  AND sh1.validity IN $validities
                WITH collect(DISTINCT sh1) AS sh1_nodes
                OPTIONAL MATCH (s1)-[]-(sh2:LtmNode)
                WHERE s1 IN sh1_nodes
                  AND sh2.subject_id = 'shared'
                  AND sh2.validity IN $validities
                  AND sh2.layer IN ['business', 'domain', 'experience']
                WITH sh1_nodes, collect(DISTINCT sh2) AS sh2_nodes
                UNWIND (sh1_nodes + sh2_nodes) AS n
                WITH DISTINCT n
                WHERE n IS NOT NULL
                RETURN properties(n) AS props, labels(n) AS lbs, true AS is_projected
                LIMIT 300
                """,
                {"own_ids": own_ids, "validities": validities},
            )
        node_rows = own_rows + proj_rows

    nodes_by_id: dict[str, dict[str, Any]] = {}
    for r in node_rows:
        nd = _clean_node_dict(r["props"], r["lbs"])
        if not nd.get("subject_id"):
            nd["subject_id"] = nd["node_id"] if nd.get("entity_type") in ("Self", "Person") else self_id
        nd["is_projected"] = bool(r.get("is_projected", False))
        nid = nd["node_id"]
        if nid not in nodes_by_id or not nd["is_projected"]:
            nodes_by_id[nid] = nd
    nodes = list(nodes_by_id.values())
    node_ids = set(nodes_by_id.keys())

    edge_rows = _run_read(
        """
        MATCH (a:LtmNode)-[r]->(b:LtmNode)
        WHERE a.node_id IN $ids AND b.node_id IN $ids
        RETURN a.node_id AS source,
               b.node_id AS target,
               type(r) AS rel_type,
               coalesce(r.weight, 1.0) AS weight,
               coalesce(r.reason, '') AS reason,
               coalesce(r.role, '') AS role,
               coalesce(r.proposed_rel, '') AS proposed_rel,
               coalesce(r.validity, 'ACTIVE') AS validity
        LIMIT 2000
        """,
        {"ids": list(node_ids)},
    )

    rev_info = get_graph_revision()
    layer_counts: dict[str, int] = {"person": 0, "domain": 0, "business": 0, "experience": 0}
    shared_counts: dict[str, int] = {"person": 0, "domain": 0, "business": 0, "experience": 0}
    for n in nodes:
        ly = n.get("layer", "business")
        layer_counts[ly] = layer_counts.get(ly, 0) + 1
        if n.get("subject_id") == "shared":
            shared_counts[ly] = shared_counts.get(ly, 0) + 1

    subjects = list_subjects(include_archived=include_archived)

    return {
        "revision": rev_info["revision"],
        "updated_at": rev_info["updated_at"],
        "last_reason": rev_info.get("last_reason", ""),
        "self_subject_id": self_id,
        "active_subject_id": filter_subject or "all",
        "subjects": subjects,
        "shared_stats": {**shared_counts, "total": sum(shared_counts.values())},
        "nodes": nodes,
        "links": edge_rows,
        "schemas": list_schemas(),
        "proposals": list_schema_proposals(),
        "stats": {
            "total_nodes": len(nodes),
            "total_links": len(edge_rows),
            "total_subjects": len(subjects),
            "shared_nodes": sum(shared_counts.values()),
            "by_layer": layer_counts,
            "pending_proposals": rev_info.get("pending_proposals", 0),
        },
    }
