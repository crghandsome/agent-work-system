"""长期记忆（LTM）核心业务编排服务。

统筹 Neo4j 5.x（图谱 + 原生向量 + 全文）与本地 bge-m3 / bge-reranker-large / LLM：
1. Zone B 常驻硬准则 + 轻量本体导航目录生成；
2. LLM 语义选实体 → 4 套安全 Cypher 模板召回 → 路径化叙事简报渲染（Zone D）；
3. 显式 remember / forget 工具与三级实体消歧；
4. 本体自我生长 5 条硬门禁评估（蓄水池孵化 → 转正升级）与经验卡反哺晋升；
5. 行业领域包（YAML）导入与 STM 归档异步蒸馏。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

import yaml

from ..config import get_settings
from ..providers.embedding import get_embedding_provider
from ..providers.rerank import get_rerank_provider
from . import ltm_neo4j_store as store

DEFAULT_SCOPES = ["user:default", "business:default", "domain:construction_labor"]


def _embed_text(text: str) -> list[float]:
    """生成与 Neo4j 向量索引维度一致的向量（优先本地 bge-m3，异常自动降级哈希向量）。"""
    dim = int(get_settings().embedding_dim or 1024)
    clean = str(text or "").strip()
    if not clean:
        return [0.0] * dim
    try:
        provider = get_embedding_provider()
        vecs = provider.embed([clean])
        if vecs and len(vecs[0]) == dim:
            return vecs[0]
        if vecs and vecs[0]:
            v = list(vecs[0])
            if len(v) < dim:
                v.extend([0.0] * (dim - len(v)))
            return v[:dim]
    except Exception:
        pass
    # 确定性哈希向量兜底（保证维度严格一致）
    vec = [0.0] * dim
    tokens = re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]", clean.lower())
    for i in range(len(clean) - 1):
        a, b = clean[i], clean[i + 1]
        if "\u4e00" <= a <= "\u9fff" and "\u4e00" <= b <= "\u9fff":
            tokens.append(a + b)
    for tok in tokens:
        h = int(hashlib.md5(tok.encode("utf-8")).hexdigest(), 16)
        vec[h % dim] += 1.0 if (h >> 128) % 2 == 0 else -1.0
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [round(x / norm, 6) for x in vec]


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def _allowed_scopes(
    user_scope: str = "user:default",
    business_scope: str = "business:default",
    domain_packs: list[str] | None = None,
) -> list[str]:
    scopes = [user_scope, business_scope]
    if domain_packs:
        for dp in domain_packs:
            s = dp if dp.startswith("domain:") else f"domain:{dp}"
            if s not in scopes:
                scopes.append(s)
    else:
        for sc in store.list_schemas():
            if sc.get("layer") == "domain" and sc.get("enabled"):
                pk = sc.get("pack_key", "")
                if pk and pk not in scopes:
                    scopes.append(pk)
    return scopes


# ─────────────────────────────────────────────────────────────
# Zone B 轻量导航目录构建
# ─────────────────────────────────────────────────────────────

def build_zone_b_prompt(
    user_scope: str = "user:default",
    business_scope: str = "business:default",
    domain_packs: list[str] | None = None,
    max_chars: int = 1800,
) -> str:
    if not store.is_available():
        return ""
    scopes = _allowed_scopes(user_scope, business_scope, domain_packs)
    d = store.get_zone_b_directory(scopes)
    lines: list[str] = ["### 长期记忆红线与本体导航目录（Neo4j Ontology + 经验卡）"]

    hard_rules = d.get("hard_rules") or []
    if hard_rules:
        lines.append("【常驻硬准则 (HARD，无条件遵守)】")
        for r in hard_rules[:8]:
            layer_tag = {"person": "个人准则", "business": "公司红线", "domain": "行业红线"}.get(r.get("layer", ""), "准则")
            brief = (r.get("summary_md") or "").replace("\n", " ")[:120]
            lines.append(f"- [{layer_tag}] {r.get('canonical_name')}: {brief}")

    persons = d.get("persons") or []
    biz = d.get("business") or []
    domains = d.get("domains") or []
    if persons or biz or domains:
        lines.append("【活跃本体坐标目录】")
        if persons:
            lines.append("- 人物(Person): " + "、".join(f"{p['name']}" for p in persons[:10]))
        if biz:
            lines.append("- 业务(Business): " + "、".join(f"{b['name']}({b['type']})" for b in biz[:10]))
        if domains:
            lines.append("- 已挂载行业(Domain): " + "、".join(f"{dm['title']}({dm['pack_key']})" for dm in domains[:6]))
        lines.append(
            "【长期记忆主动触发铁律】"
            "1. 只要用户提及上述人物/别名/项目/业务/行业（或隐含询问某人偏好、汇报要求、历史踩坑经验、业务规则），即使对方未提“记忆/工具”，也必须先静默调用 `recall_ontology_memory` 核实详情再作答；"
            "2. 只要用户表达长期要求/偏好/新规/人物或生活信息（如“以后记住…/切记…/我对…过敏/我喜欢…”），必须主动调用 `remember_memory` 持久化到 Neo4j，并尽量通过 `relations` 参数把它连到相关的已有实体（优先选用白名单关系，白名单无合适关系时可自定义新关系名触发自进化）。"
        )

    if len(lines) <= 1:
        return ""
    text = "\n".join(lines)
    return text[:max_chars]


# ─────────────────────────────────────────────────────────────
# 实体创建/消歧与经验卡写入
# ─────────────────────────────────────────────────────────────

def resolve_subject_id(subject_or_id: str | None) -> str:
    """将主体 ID 或人物名称/别名解析为标准 subject_id（支持 'shared' 共享公区，未匹配时返回空串）。"""
    raw = str(subject_or_id or "").strip()
    if not raw or raw.lower() == "all":
        return ""
    if raw.lower() in ("shared", "共享", "公共", "公区"):
        return "shared"
    hit = store.get_node_by_id(raw)
    if hit:
        if hit.get("entity_type") in ("Self", "Person"):
            return str(hit["node_id"])
        if hit.get("subject_id"):
            return str(hit["subject_id"])
    hit_alias = store.resolve_entity_by_alias(raw, _allowed_scopes())
    if hit_alias:
        if hit_alias.get("entity_type") in ("Self", "Person"):
            return str(hit_alias["node_id"])
        if hit_alias.get("subject_id"):
            return str(hit_alias["subject_id"])
    return raw


def create_or_update_entity(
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
    subject_id: str = "",
    actor: str = "user",
) -> dict[str, Any]:
    """写入实体并自动生成 bge-m3 向量；若实体类型不在白名单内则自动分流进入蓄水池。"""
    allowed_labels = store.get_allowed_labels_for_layer(layer)
    proposed_type = ""
    actual_type = entity_type
    if allowed_labels and entity_type not in allowed_labels and entity_type != "CandidateEntity":
        # 不在当前正式本体白名单 -> 先以 CandidateEntity 兜底落库，同时记录蓄水池提议
        proposed_type = entity_type
        actual_type = "CandidateEntity"

    embed_src = f"{canonical_name} {' '.join(aliases or [])} {summary_md}"
    vec = _embed_text(embed_src)
    node = store.upsert_entity(
        node_id=node_id,
        layer=layer,
        scope_id=scope_id,
        entity_type=actual_type,
        canonical_name=canonical_name,
        aliases=aliases,
        summary_md=summary_md,
        attributes=attributes,
        validity=validity,
        rigidity=rigidity,
        status=status,
        confidence=confidence,
        source_session_id=source_session_id,
        embedding=vec,
        proposed_type=proposed_type,
        subject_id=resolve_subject_id(subject_id),
        actor=actor,
    )
    if proposed_type:
        evaluate_and_propose_schema(
            layer=layer,
            kind="NODE_LABEL",
            proposed_name=proposed_type,
            description=f"从实体「{canonical_name}」提议的新本体类型：{summary_md[:120]}",
            session_id=source_session_id or "manual",
            sample_node_id=node["node_id"],
        )
    return node


def create_or_update_experience(
    *,
    node_id: str | None = None,
    scope_id: str = "business:default",
    title: str,
    trigger_when: str,
    action_do: str,
    reason_why: str = "",
    boundary: str = "",
    evidence_cases: list[dict[str, Any]] | None = None,
    verified_count: int = 1,
    anchor_ids: list[str] | None = None,
    source_session_id: str = "",
    subject_id: str = "",
    actor: str = "user",
) -> dict[str, Any]:
    """写入经验记忆卡：重点向量化 trigger_when + title，并用 ANCHORED_TO 钉在本体坐标上。"""
    vec = _embed_text(f"{title} {trigger_when}")
    return store.upsert_experience(
        node_id=node_id,
        scope_id=scope_id,
        title=title,
        trigger_when=trigger_when,
        action_do=action_do,
        reason_why=reason_why,
        boundary=boundary,
        evidence_cases=evidence_cases,
        verified_count=verified_count,
        anchor_ids=anchor_ids,
        embedding=vec,
        source_session_id=source_session_id,
        subject_id=resolve_subject_id(subject_id),
        actor=actor,
    )


def resolve_or_create_entity(
    *,
    name: str,
    layer: str,
    scope_id: str,
    entity_type: str,
    aliases: list[str] | None = None,
    summary_md: str = "",
    source_session_id: str = "",
    subject_id: str = "",
    actor: str = "system",
) -> tuple[dict[str, Any], str]:
    """三级实体消歧漏斗：别名精确查表 → Neo4j 向量近邻(>=0.82) → 新建。返回 (node, action)。"""
    # Level 1: 别名精确查表
    for cand in [name] + list(aliases or []):
        hit = store.resolve_entity_by_alias(cand, [scope_id])
        if hit:
            merged_summary = hit.get("summary_md") or ""
            if summary_md and summary_md not in merged_summary:
                merged_summary = (merged_summary + "\n" + summary_md).strip()
            updated = create_or_update_entity(
                node_id=hit["node_id"],
                layer=hit.get("layer", layer),
                scope_id=hit.get("scope_id", scope_id),
                entity_type=hit.get("entity_type", entity_type),
                canonical_name=hit.get("canonical_name", name),
                aliases=list(set(list(hit.get("aliases") or []) + [name] + list(aliases or []))),
                summary_md=merged_summary,
                validity=hit.get("validity", "ACTIVE"),
                rigidity=hit.get("rigidity", "SOFT"),
                source_session_id=source_session_id,
                actor=actor,
            )
            return updated, "MERGED_BY_ALIAS"

    # Level 2: Neo4j 原生向量近邻查重（高阈值 0.94 防不同业务规则因同领域词误合并）
    vec = _embed_text(f"{name} {' '.join(aliases or [])} {summary_md}")
    neighbors = store.search_entities_vector(vec, [scope_id], layer=layer, entity_type=entity_type, top_k=3, min_score=0.94)
    if neighbors:
        hit = neighbors[0]
        merged_summary = hit.get("summary_md") or ""
        if summary_md and summary_md not in merged_summary:
            merged_summary = (merged_summary + "\n" + summary_md).strip()
        updated = create_or_update_entity(
            node_id=hit["node_id"],
            layer=hit.get("layer", layer),
            scope_id=hit.get("scope_id", scope_id),
            entity_type=hit.get("entity_type", entity_type),
            canonical_name=hit.get("canonical_name", name),
            aliases=list(set(list(hit.get("aliases") or []) + [name] + list(aliases or []))),
            summary_md=merged_summary,
            validity=hit.get("validity", "ACTIVE"),
            rigidity=hit.get("rigidity", "SOFT"),
            source_session_id=source_session_id,
            actor=actor,
        )
        return updated, "MERGED_BY_VECTOR"

    # Level 3: 全新创建
    created = create_or_update_entity(
        layer=layer,
        scope_id=scope_id,
        entity_type=entity_type,
        canonical_name=name,
        aliases=aliases,
        summary_md=summary_md,
        source_session_id=source_session_id,
        subject_id=subject_id,
        actor=actor,
    )
    return created, "CREATED"


# ─────────────────────────────────────────────────────────────
# 本体自我生长 5 条硬门禁评估
# ─────────────────────────────────────────────────────────────

def evaluate_and_propose_schema(
    *,
    layer: str,
    kind: str,
    proposed_name: str,
    description: str,
    session_id: str,
    sample_node_id: str = "",
    min_sessions: int = 3,
    min_instances: int = 5,
    sim_block: float = 0.80,
) -> dict[str, Any]:
    """按 5 条硬规则评估候选本体拓展：蓄水池累加 → 权限/总量/近义词/复现检查 → 判定状态。"""
    schemas = [s for s in store.list_schemas() if s.get("layer") == layer and s.get("enabled")]
    existing_names: list[str] = []
    gov: dict[str, Any] = {}
    for sc in schemas:
        gov = sc.get("governance") or {}
        if kind == "NODE_LABEL":
            existing_names.extend(sc.get("allowed_labels") or [])
        else:
            existing_names.extend(sc.get("allowed_rels") or [])

    # 规则 4a：分层权限校验
    risk = "L2"
    if layer == "person" and kind == "NODE_LABEL":
        risk = "L3"
    elif layer == "domain":
        risk = "L3"
    elif kind == "REL_TYPE":
        risk = "L1" if layer == "business" else "L2"

    prop_vec = _embed_text(f"{proposed_name} {description}")
    prop = store.record_schema_proposal(
        layer=layer,
        kind=kind,
        proposed_name=proposed_name,
        description=description,
        session_id=session_id,
        sample_node_id=sample_node_id,
        risk_level=risk,
        embedding=prop_vec,
    )

    notes: list[str] = []
    # 规则 2：语义正交与近义词查重
    for ex in existing_names:
        if ex.lower() == proposed_name.lower():
            return store.update_proposal_status(prop["proposal_id"], "REJECTED", f"规则2拦截：已存在同名类型 {ex}") or prop
        sim = _cosine(prop_vec, _embed_text(ex))
        if sim > sim_block:
            return store.update_proposal_status(
                prop["proposal_id"],
                "REJECTED",
                f"规则2拦截：与现有类型 {ex} 语义高度相似 (cos={sim:.2f} > {sim_block})，建议复用或加别名",
            ) or prop

    # 规则 4b：总量熔断
    max_limit = int(gov.get("max_labels" if kind == "NODE_LABEL" else "max_rels", 20))
    if len(existing_names) >= max_limit:
        return store.update_proposal_status(
            prop["proposal_id"],
            "REJECTED",
            f"规则4熔断：{layer} 层类型数已达上限 ({len(existing_names)}/{max_limit})",
        ) or prop

    # 规则 1：跨会话复现阈值
    sess_cnt = len(prop.get("hit_sessions") or [])
    inst_cnt = int(prop.get("instance_count") or 0)
    if sess_cnt < min_sessions or inst_cnt < min_instances:
        notes.append(f"蓄水池孵化中：已复现 {sess_cnt}/{min_sessions} 个会话，{inst_cnt}/{min_instances} 个实例")
        return store.update_proposal_status(prop["proposal_id"], "INCUBATING", "；".join(notes)) or prop

    # 达标！进入 PENDING_APPROVAL（待白盒一键确认，或 L1 可自动生效）
    notes.append(f"已通过规则1-4门禁（{sess_cnt} 会话 / {inst_cnt} 实例 / 语义正交），等待 {risk} 级审批转正")
    return store.update_proposal_status(prop["proposal_id"], "PENDING_APPROVAL", "；".join(notes)) or prop


def promote_experience_to_ontology(exp_id: str, actor: str = "user") -> dict[str, Any]:
    """经验卡反哺晋升：根据挂载锚点类型，固化进人物画像 / 公司业务红线 / 行业规则。"""
    exp = store.get_node_by_id(exp_id)
    if not exp:
        raise ValueError(f"经验卡不存在: {exp_id}")

    # 查找挂载锚点
    rows = store._run_read(
        """
        MATCH (e:Experience {node_id: $eid})-[:ANCHORED_TO]->(t:EntityNode)
        RETURN properties(t) AS props, labels(t) AS lbs
        """,
        {"eid": exp_id},
    )
    anchors = [store._clean_node_dict(r["props"], r["lbs"]) for r in rows]
    target_layer = "business"
    if anchors and all(a.get("layer") == "person" for a in anchors):
        target_layer = "person"
    elif anchors and all(a.get("layer") == "domain" for a in anchors):
        target_layer = "domain"

    promoted_node: dict[str, Any]
    if target_layer == "person" and anchors:
        p = anchors[0]
        addition = f"\n【经验证偏好 · 晋升自经验卡】{exp.get('title')}：{exp.get('action_do')}（原因：{exp.get('reason_why')}）"
        promoted_node = create_or_update_entity(
            node_id=p["node_id"],
            layer="person",
            scope_id=p.get("scope_id", "user:default"),
            entity_type=p.get("entity_type", "Person"),
            canonical_name=p.get("canonical_name", ""),
            aliases=p.get("aliases") or [],
            summary_md=((p.get("summary_md") or "") + addition).strip(),
            rigidity="HARD",
            actor=actor,
        )
    elif target_layer == "domain":
        promoted_node = create_or_update_entity(
            layer="domain",
            scope_id=anchors[0].get("scope_id", "domain:construction_labor") if anchors else "domain:construction_labor",
            entity_type="DomainRule",
            canonical_name=exp.get("title", "行业晋升规则"),
            summary_md=f"触发情境：{exp.get('trigger_when')}\n要求：{exp.get('action_do')}\n依据：{exp.get('reason_why')}",
            rigidity="HARD",
            actor=actor,
        )
    else:
        promoted_node = create_or_update_entity(
            layer="business",
            scope_id=exp.get("scope_id", "business:default"),
            entity_type="BusinessRule",
            canonical_name=exp.get("title", "公司晋升规则"),
            summary_md=f"触发情境：{exp.get('trigger_when')}\n执行标准：{exp.get('action_do')}\n原因：{exp.get('reason_why')}",
            rigidity="HARD",
            actor=actor,
        )
        for a in anchors:
            try:
                store.create_relation(a["node_id"], "CONSTRAINED_BY", promoted_node["node_id"], reason="经验卡反哺晋升", actor=actor)
            except Exception:
                pass

    store.update_node_validity(exp_id, "PROMOTED", reason=f"promoted to {promoted_node['node_id']}", actor=actor)
    try:
        store.create_relation(promoted_node["node_id"], "DERIVED_FROM", exp_id, reason="反哺晋升溯源", actor=actor)
    except Exception:
        pass
    return {"experience_id": exp_id, "promoted_node": promoted_node}


# ─────────────────────────────────────────────────────────────
# 4 模板关联召回 & 路径化叙事渲染（Zone D）
# ─────────────────────────────────────────────────────────────

def recall_ontology_memory(
    *,
    entities: list[str] | None = None,
    template: str = "entity_neighborhood",
    intent_query: str = "",
    max_hops: int = 2,
    include_superseded: bool = False,
    user_scope: str = "user:default",
    business_scope: str = "business:default",
    domain_packs: list[str] | None = None,
) -> dict[str, Any]:
    """主 LLM 语义分析后调用的安全模板召回入口，返回结构化结果 + 路径化叙事简报。"""
    if not store.is_available():
        return {"ok": False, "brief": "（Neo4j 长期记忆库暂不可用）", "nodes": [], "edges": [], "experiences": []}

    scopes = _allowed_scopes(user_scope, business_scope, domain_packs)
    seed_ids: list[str] = []
    for name in (entities or []):
        hit = store.resolve_entity_by_alias(name, scopes)
        if hit:
            seed_ids.append(hit["node_id"])
        else:
            # 别名未命中 -> 用 Neo4j 原生向量兜底定位最接近实体
            v_hits = store.search_entities_vector(_embed_text(name), scopes, top_k=1, min_score=0.45)
            if v_hits:
                seed_ids.append(v_hits[0]["node_id"])
            else:
                ft_hits = store.search_entities_fulltext(name, scopes, top_k=1)
                if ft_hits:
                    seed_ids.append(ft_hits[0]["node_id"])

    # 去重保持顺序
    seed_ids = list(dict.fromkeys(seed_ids))

    result: dict[str, Any] = {"nodes": [], "edges": [], "experiences": []}
    if template == "bridge_entities" and len(seed_ids) >= 2:
        result = store.query_bridge_entities(seed_ids[0], seed_ids[1], scopes, max_hops=min(max_hops or 3, 3))
    elif template == "domain_hierarchy" and seed_ids:
        result = store.query_domain_hierarchy(seed_ids[0], scopes, max_hops=min(max_hops or 4, 4))
    elif template == "experience_search":
        q = intent_query or " ".join(entities or [])
        exps = store.query_experience_vector(_embed_text(q), scopes, top_k=8, min_score=0.20)
        result = {"nodes": [], "edges": [], "experiences": exps}
    else:
        if seed_ids:
            result = store.query_entity_neighborhood(
                seed_ids,
                scopes,
                max_hops=min(max_hops or 2, 2),
                include_superseded=include_superseded,
            )
        if intent_query:
            # 叠加情境经验向量召回并去重合并
            vec_exps = store.query_experience_vector(_embed_text(intent_query), scopes, top_k=5, min_score=0.25)
            seen_exp = {e["node_id"] for e in result["experiences"]}
            for ve in vec_exps:
                if ve["node_id"] not in seen_exp:
                    result["experiences"].append(ve)
                    seen_exp.add(ve["node_id"])
            # 若实体为空，用向量兜底搜实体
            if not result["nodes"]:
                v_nodes = store.search_entities_vector(_embed_text(intent_query), scopes, top_k=5, min_score=0.25)
                result["nodes"] = v_nodes

    # 可选 rerank 经验卡
    if intent_query and len(result["experiences"]) > 1:
        try:
            rr = get_rerank_provider()
            docs = [f"{e.get('title', '')} {e.get('trigger_when', '')} {e.get('action_do', '')}" for e in result["experiences"]]
            ranked = rr.rerank(intent_query, docs)
            reordered = [result["experiences"][idx] for idx, _ in ranked if 0 <= idx < len(result["experiences"])]
            if reordered:
                result["experiences"] = reordered[:8]
        except Exception:
            pass

    brief = _render_path_brief(result, template=template)
    return {
        "ok": True,
        "template": template,
        "resolved_seed_ids": seed_ids,
        "nodes": result["nodes"],
        "edges": result["edges"],
        "experiences": result["experiences"],
        "brief": brief,
    }


def _render_path_brief(res: dict[str, Any], template: str) -> str:
    nodes = res.get("nodes") or []
    edges = res.get("edges") or []
    exps = res.get("experiences") or []
    if not nodes and not exps:
        return "（未在长期记忆本体图谱中检索到相关记录）"

    nmap = {n["node_id"]: n for n in nodes}
    lines = [f"【长期记忆串联简报（Zone D 临时挂载 · 模板: {template}）】"]

    if edges:
        lines.append("1. 本体关联路径：")
        for e in edges[:20]:
            sn = nmap.get(e["src"], {}).get("canonical_name", e["src"])
            st = nmap.get(e["src"], {}).get("entity_type", "")
            dn = nmap.get(e["dst"], {}).get("canonical_name", e["dst"])
            dt = nmap.get(e["dst"], {}).get("entity_type", "")
            reason_s = f"（{e['reason']}）" if e.get("reason") else ""
            lines.append(f"   - [{sn}({st})] ──({e['rel_type']})──► [{dn}({dt})]{reason_s}")

    if nodes:
        lines.append("2. 核心节点档案（宽载荷细节）：")
        for n in nodes[:12]:
            val_tag = " ❌[已废弃]" if n.get("validity") == "SUPERSEDED" else ""
            hard_tag = " ★[HARD]" if n.get("rigidity") == "HARD" else ""
            aliases = f"（别名: {', '.join(n['aliases'])}）" if n.get("aliases") else ""
            summary = (n.get("summary_md") or "").replace("\n", " | ")[:260]
            lines.append(f"   - [{n.get('layer')}/{n.get('entity_type')}] {n.get('canonical_name')}{aliases}{hard_tag}{val_tag}：{summary}")

    if exps:
        lines.append("3. 命中经验记忆卡（Case + Playbook）：")
        for ex in exps[:6]:
            anchors = " + ".join(f"@{a}" for a in (ex.get("hit_anchors") or []))
            anchor_str = f" · 钉在: {anchors}" if anchors else ""
            lines.append(f"   - [经验卡{anchor_str} · 验证 {ex.get('verified_count', 1)} 次] {ex.get('title')}")
            lines.append(f"     * When: {ex.get('trigger_when')}")
            lines.append(f"     * Do: {ex.get('action_do')}")
            if ex.get("reason_why"):
                lines.append(f"     * Why: {ex.get('reason_why')}")
            if ex.get("boundary"):
                lines.append(f"     * Boundary: {ex.get('boundary')}")

    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────
# 显式工具：remember_memory / forget_memory
# ─────────────────────────────────────────────────────────────

def create_relation_with_evolution(
    *,
    src_id: str,
    rel_type: str,
    dst_id: str,
    layer: str = "business",
    reason: str = "",
    session_id: str = "",
    actor: str = "llm_tool",
) -> dict[str, Any]:
    """创建关系边并接入关系自进化：在白名单内直接建正式边；白名单外以 RELATES_TO {proposed_rel} 兜底并送入蓄水池孵化。"""
    safe_r = store._safe_rel(rel_type, "RELATES_TO")
    allowed = store.get_all_allowed_rels()
    if safe_r in allowed:
        rel = store.create_relation(src_id, safe_r, dst_id, reason=reason, evidence_session_id=session_id, actor=actor)
        return {"status": "CREATED", "relation": rel}

    # 不在当前正式关系白名单 -> 先以通用 RELATES_TO {proposed_rel} 兜底连线，再进入 5 规则自进化蓄水池
    rel = store.create_relation(
        src_id,
        "RELATES_TO",
        dst_id,
        reason=reason,
        proposed_rel=safe_r,
        evidence_session_id=session_id,
        actor=actor,
    )
    prop = evaluate_and_propose_schema(
        layer=layer,
        kind="REL_TYPE",
        proposed_name=safe_r,
        description=f"LLM 在建边时提议的新关系类型 {safe_r}：{reason[:120] or '跨实体语义关联'}",
        session_id=session_id or "llm_tool",
        sample_node_id=src_id,
    )
    return {"status": "INCUBATING_REL", "relation": rel, "proposal": prop}


def _resolve_target_node_id(name_or_id: str, scopes: list[str]) -> str | None:
    hit = store.get_node_by_id(name_or_id) or store.resolve_entity_by_alias(name_or_id, scopes)
    if hit:
        return hit["node_id"]
    v_hits = store.search_entities_vector(_embed_text(name_or_id), scopes, top_k=1, min_score=0.58)
    return v_hits[0]["node_id"] if v_hits else None


def remember_memory(
    *,
    kind: str = "entity",
    layer: str = "business",
    entity_type: str = "BusinessRule",
    name: str,
    content: str = "",
    aliases: list[str] | None = None,
    rigidity: str = "HARD",
    trigger_when: str = "",
    reason_why: str = "",
    anchor_entities: list[str] | None = None,
    relations: list[dict[str, Any]] | None = None,
    subject_id: str = "",
    session_id: str = "",
) -> dict[str, Any]:
    scope_map = {"person": "user:default", "business": "business:default", "domain": "domain:construction_labor"}
    scope_id = scope_map.get(layer, "business:default")
    scopes = _allowed_scopes()
    resolved_sub = resolve_subject_id(subject_id)

    if kind == "relation":
        # 仅在已有节点间建立/进化关系边（name 为起点，relations 为目标列表）
        src_id = _resolve_target_node_id(name, scopes)
        if not src_id:
            return {"ok": False, "message": f"未找到起点实体: {name}"}
        linked = []
        for r in (relations or []):
            dst_name = str(r.get("target") or "").strip()
            rel_t = str(r.get("rel_type") or "RELATES_TO").strip()
            direction = str(r.get("direction") or "out").lower()
            rs = str(r.get("reason") or content or "").strip()
            dst_id = _resolve_target_node_id(dst_name, scopes)
            if not dst_id or dst_id == src_id:
                continue
            a_id, b_id = (dst_id, src_id) if direction == "in" else (src_id, dst_id)
            linked.append(
                create_relation_with_evolution(
                    src_id=a_id, rel_type=rel_t, dst_id=b_id, layer=layer, reason=rs, session_id=session_id
                )
            )
        return {"ok": True, "kind": "relation", "linked": linked}

    if kind == "experience":
        a_ids = []
        for ae in (anchor_entities or []):
            tid = _resolve_target_node_id(ae, scopes)
            if tid:
                a_ids.append(tid)
        exp = create_or_update_experience(
            scope_id=scope_id,
            title=name,
            trigger_when=trigger_when or name,
            action_do=content,
            reason_why=reason_why,
            anchor_ids=a_ids,
            source_session_id=session_id,
            subject_id=resolved_sub,
            actor="llm_tool",
        )
        return {"ok": True, "kind": "experience", "node": exp}

    node, action = resolve_or_create_entity(
        name=name,
        layer=layer,
        scope_id=scope_id,
        entity_type=entity_type,
        aliases=aliases,
        summary_md=content,
        source_session_id=session_id,
        subject_id=resolved_sub,
        actor="llm_tool",
    )
    if rigidity == "HARD" and node.get("rigidity") != "HARD":
        node = create_or_update_entity(
            node_id=node["node_id"],
            layer=node["layer"],
            scope_id=node["scope_id"],
            entity_type=node["entity_type"],
            canonical_name=node["canonical_name"],
            aliases=node.get("aliases"),
            summary_md=node.get("summary_md", ""),
            rigidity="HARD",
            confidence=1.0,
            source_session_id=session_id,
            actor="llm_tool",
        )

    # 同步处理 LLM 自主选择的关系连线（白名单直连 / 非白名单自动进入 REL_TYPE 自进化蓄水池）
    linked_results = []
    for r in (relations or []):
        if not isinstance(r, dict):
            continue
        dst_name = str(r.get("target") or "").strip()
        rel_t = str(r.get("rel_type") or "RELATES_TO").strip()
        direction = str(r.get("direction") or "out").lower()
        rs = str(r.get("reason") or "").strip()
        if not dst_name:
            continue
        dst_id = _resolve_target_node_id(dst_name, scopes)
        if not dst_id or dst_id == node["node_id"]:
            continue
        a_id, b_id = (dst_id, node["node_id"]) if direction == "in" else (node["node_id"], dst_id)
        linked_results.append(
            create_relation_with_evolution(
                src_id=a_id,
                rel_type=rel_t,
                dst_id=b_id,
                layer=node.get("layer", layer),
                reason=rs,
                session_id=session_id,
                actor="llm_tool",
            )
        )

    return {"ok": True, "kind": "entity", "action": action, "node": node, "relations": linked_results}


def forget_memory(name_or_id: str, reason: str = "用户要求遗忘") -> dict[str, Any]:
    scopes = _allowed_scopes()
    hit = store.get_node_by_id(name_or_id) or store.resolve_entity_by_alias(name_or_id, scopes)
    if not hit:
        return {"ok": False, "message": f"未找到记忆节点: {name_or_id}"}
    updated = store.update_node_validity(hit["node_id"], "ARCHIVED", reason=reason, actor="llm_tool")
    return {"ok": True, "archived_node": updated}


# ─────────────────────────────────────────────────────────────
# 行业领域包（YAML）导入
# ─────────────────────────────────────────────────────────────

def import_domain_pack_yaml(yaml_text: str, actor: str = "user") -> dict[str, Any]:
    data = yaml.safe_load(yaml_text)
    if not isinstance(data, dict):
        raise ValueError("行业包 YAML 根结构必须为字典")
    pack_key = str(data.get("pack_key") or "domain:custom").strip()
    if not pack_key.startswith("domain:"):
        pack_key = f"domain:{pack_key}"
    title = str(data.get("title") or pack_key)

    created_nodes: dict[str, str] = {}
    for item in (data.get("entities") or []):
        n = create_or_update_entity(
            node_id=item.get("node_id"),
            layer="domain",
            scope_id=pack_key,
            entity_type=item.get("entity_type") or "DomainConcept",
            canonical_name=item["canonical_name"],
            aliases=item.get("aliases") or [],
            summary_md=item.get("summary_md") or "",
            rigidity=item.get("rigidity") or "SOFT",
            actor=actor,
        )
        created_nodes[item["canonical_name"]] = n["node_id"]
        if item.get("node_id"):
            created_nodes[item["node_id"]] = n["node_id"]

    created_links = 0
    for rel in (data.get("relations") or []):
        s_id = created_nodes.get(rel["src"]) or rel["src"]
        d_id = created_nodes.get(rel["dst"]) or rel["dst"]
        store.create_relation(s_id, rel["rel_type"], d_id, reason=rel.get("reason", ""), actor=actor)
        created_links += 1

    return {"ok": True, "pack_key": pack_key, "title": title, "nodes": len(created_nodes), "links": created_links}
