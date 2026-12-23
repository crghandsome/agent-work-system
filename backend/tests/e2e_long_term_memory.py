"""长期记忆（Neo4j 5.x 本体图谱 + 挂载式经验卡 + 自我生长）端到端测试与测试数据预置脚本。

注意：本脚本运行完成后刻意保留全部测试数据在 Neo4j 中，供用户在侧边栏「3D 本体图谱」中直接浏览、交互、批准进化与修剪。
"""
from __future__ import annotations

import json
import sys
import httpx

BASE = "http://localhost:8900"


def post(path: str, payload: dict) -> dict:
    r = httpx.post(f"{BASE}{path}", json=payload, timeout=30.0)
    assert r.status_code == 200, f"POST {path} failed ({r.status_code}): {r.text}"
    return r.json()


def get(path: str) -> dict:
    r = httpx.get(f"{BASE}{path}", timeout=30.0)
    assert r.status_code == 200, f"GET {path} failed ({r.status_code}): {r.text}"
    return r.json()


def main() -> None:
    print("=== 1. 检查 Neo4j 长期记忆健康状态 ===")
    h = get("/api/ltm/health")
    assert h["ok"] and h["neo4j"], f"Neo4j not ready: {h}"
    print(f"  OK: revision={h['revision']}, nodes={h['node_count']}, edges={h['edge_count']}")

    print("=== 2. 导入行业领域包 YAML (Layer 2: domain:construction_labor) ===")
    domain_yaml = """
pack_key: domain:construction_labor
title: 建筑劳务与工资保障行业本体
entities:
  - node_id: dom_labor_root
    entity_type: DomainConcept
    canonical_name: 建筑劳务用工
    aliases: ["建筑劳务", "工地用工"]
    summary_md: 建筑工程领域总包、分包与班组劳务用工全生命周期管理体系。
  - node_id: dom_special_craft
    entity_type: DomainConcept
    canonical_name: 特种工种
    aliases: ["技术工种"]
    summary_md: 建筑施工中需专业技能或持证上岗的核心工种类别。
  - node_id: dom_rebar_worker
    entity_type: DomainConcept
    canonical_name: 钢筋工
    aliases: ["铁工", "绑扎工"]
    summary_md: 负责钢筋加工、绑扎与安装的工种，常规日薪参考区间 320~480 元/天。
  - node_id: dom_carpenter
    entity_type: DomainConcept
    canonical_name: 木工
    aliases: ["模板工", "支模工"]
    summary_md: 负责模板支设与拆除的工种，常规日薪参考区间 300~450 元/天。
  - node_id: dom_wage_benchmark
    entity_type: DomainRule
    canonical_name: 建筑劳务工种单价基准
    aliases: ["工种单价参考", "行业薪资基准"]
    rigidity: HARD
    summary_md: 依据地区建筑劳务市场行情与保障农民工工资支付条例制定的各工种合理日薪基准范围。
  - node_id: dom_stage_attendance
    entity_type: DomainStage
    canonical_name: 考勤与计量核算阶段
    aliases: ["考勤核算", "工时计量"]
    summary_md: 实名制打卡考勤采集、班组工作量复核与月度薪资核算的关键业务阶段。
relations:
  - src: dom_special_craft
    rel_type: IS_A
    dst: dom_labor_root
    reason: 工种层级归属
  - src: dom_rebar_worker
    rel_type: IS_A
    dst: dom_special_craft
    reason: 钢筋工属于核心技术工种
  - src: dom_carpenter
    rel_type: IS_A
    dst: dom_special_craft
    reason: 木工属于核心技术工种
  - src: dom_wage_benchmark
    rel_type: GOVERNS
    dst: dom_rebar_worker
    reason: 约束钢筋工合理薪资区间
  - src: dom_wage_benchmark
    rel_type: GOVERNS
    dst: dom_carpenter
    reason: 约束木工合理薪资区间
"""
    imp = post("/api/ltm/packs/import", {"yaml_text": domain_yaml})
    assert imp["ok"] and imp["links"] >= 5
    print(f"  OK: imported pack={imp['pack_key']}, nodes={imp['nodes']}, links={imp['links']}")

    print("=== 3. 构建用户画像本体 (Layer 1: person:default) ===")
    p_self = post("/api/ltm/entities", {
        "node_id": "per_self",
        "layer": "person", "scope_id": "user:default", "entity_type": "Self",
        "canonical_name": "我(项目负责人)", "aliases": ["本人", "我"],
        "rigidity": "HARD",
        "summary_md": "负责平台研发与劳务风控项目交付。硬偏好：回复简洁直给结论；代码修改带类型注解；破坏性操作前必须二次确认。",
    })["node"]
    p_zhang = post("/api/ltm/entities", {
        "node_id": "per_zhangzong",
        "layer": "person", "scope_id": "user:default", "entity_type": "Person",
        "canonical_name": "张总", "aliases": ["张三", "商务老张", "三哥"],
        "summary_md": "【沟通风格】偏爱首页先看高风险汇总表与结论，反感长篇背景铺垫。\n【雷区】月底结算期对数据口径极度严格，未核对完的草稿切忌提前发他。\n【职责】商务部负责人，终审所有劳务月报与异常工资预警。",
    })["node"]
    p_wang = post("/api/ltm/entities", {
        "node_id": "per_wanggong",
        "layer": "person", "scope_id": "user:default", "entity_type": "Person",
        "canonical_name": "王工", "aliases": ["王经理", "老王"],
        "summary_md": "贵阳工地现场项目经理，熟悉一线班组考勤与分包商情况，习惯语音或简短清单沟通。",
    })["node"]
    p_li = post("/api/ltm/entities", {
        "node_id": "per_laoli",
        "layer": "person", "scope_id": "user:default", "entity_type": "Person",
        "canonical_name": "老李", "aliases": ["李工", "研发老李"],
        "summary_md": "后端与数据报表核心研发，负责黔薪保接口对接与周报/月报自动化脚本维护。",
    })["node"]
    org_biz = post("/api/ltm/entities", {
        "node_id": "org_commercial",
        "layer": "person", "scope_id": "user:default", "entity_type": "OrgGroup",
        "canonical_name": "商务合规部", "aliases": ["商务部"],
        "summary_md": "负责公司劳务结算审核、分包风控与月报终审。",
    })["node"]
    org_gy = post("/api/ltm/entities", {
        "node_id": "org_guiyang",
        "layer": "person", "scope_id": "user:default", "entity_type": "OrgGroup",
        "canonical_name": "贵阳项目部", "aliases": ["贵阳一线"],
        "summary_md": "负责贵阳片区在建工地施工与劳务实名制管理。",
    })["node"]

    for s, r, d, rs in [
        (p_zhang["node_id"], "BELONGS_TO", org_biz["node_id"], "部门负责人"),
        (p_wang["node_id"], "BELONGS_TO", org_gy["node_id"], "项目部经理"),
        (p_self["node_id"], "REPORTS_TO", p_zhang["node_id"], "项目汇报线"),
        (p_self["node_id"], "COLLABORATES_WITH", p_li["node_id"], "技术研发协作"),
        (p_self["node_id"], "COLLABORATES_WITH", p_wang["node_id"], "现场数据对接"),
        (p_zhang["node_id"], "EXPERT_IN", "dom_wage_benchmark", "精通劳务单价风控标准"),
    ]:
        post("/api/ltm/relations", {"src_id": s, "rel_type": r, "dst_id": d, "reason": rs})
    print("  OK: created 6 person/org nodes & 6 relations")

    print("=== 4. 构建公司/个人业务本体 (Layer 3: business:default) + 决策版本替代 ===")
    biz_line = post("/api/ltm/entities", {
        "node_id": "biz_line_wage",
        "layer": "business", "scope_id": "business:default", "entity_type": "BusinessLine",
        "canonical_name": "劳务工资风控核查业务线", "aliases": ["工资核查业务"],
        "summary_md": "公司核心风控业务线：按月核查各在建工地实名制考勤与代发工资，识别虚报工日与异常单价。",
    })["node"]
    biz_sys = post("/api/ltm/entities", {
        "node_id": "biz_sys_qxb",
        "layer": "business", "scope_id": "business:default", "entity_type": "BusinessSystem",
        "canonical_name": "黔薪保数据源系统", "aliases": ["黔薪保", "qxb"],
        "summary_md": "公司对接的劳务实名制与工资代发核心数据源，本地缓存于 qxb_caches 表。",
    })["node"]
    biz_rule = post("/api/ltm/entities", {
        "node_id": "biz_rule_wage_13x",
        "layer": "business", "scope_id": "business:default", "entity_type": "BusinessRule",
        "canonical_name": "本公司异常日薪红线", "aliases": ["1.3倍预警红线", "异常单价红线"],
        "rigidity": "HARD",
        "summary_md": "公司内部风控红线：任一工种实发日薪超过行业基准上限 1.3 倍，或月考勤超 31 天，必须自动标红预警并附分包明细。",
    })["node"]
    proj_gy = post("/api/ltm/entities", {
        "node_id": "biz_proj_guiyang",
        "layer": "business", "scope_id": "business:default", "entity_type": "Project",
        "canonical_name": "贵阳工地12月工资核查", "aliases": ["贵阳工地", "贵阳核查专项"],
        "summary_md": "重点核查贵阳工地钢筋工与木工 12 月考勤及薪资异常波动，需在 12 月 20 日前交付核查报告给张总评审。",
    })["node"]
    proj_rpt = post("/api/ltm/entities", {
        "node_id": "biz_proj_monthly_rpt",
        "layer": "business", "scope_id": "business:default", "entity_type": "Project",
        "canonical_name": "12月劳务月报审批", "aliases": ["劳务月报", "月报评审"],
        "summary_md": "公司月度劳务风控汇总报告编制与商务部终审流程。",
    })["node"]
    ep_dup = post("/api/ltm/entities", {
        "node_id": "biz_ep_dup_punch",
        "layer": "business", "scope_id": "business:default", "entity_type": "Episode",
        "canonical_name": "11月考勤重复打卡误报事件", "aliases": ["重复打卡踩坑"],
        "summary_md": "2026-11 月核查贵阳工地时，某分包商导出的考勤表含重复打卡行，未去重导致折算日薪偏低 30% 并漏报异常。",
    })["node"]
    comm_detail = post("/api/ltm/entities", {
        "node_id": "biz_comm_subdetail",
        "layer": "business", "scope_id": "business:default", "entity_type": "Commitment",
        "canonical_name": "向张总补交贵阳工地分包商明细", "aliases": ["分包商明细待办"],
        "summary_md": "张总上周明确要求：本月贵阳工地核查报告必须在正文第 2 页附带分包商异常明细表（截止 2026-12-20）。",
    })["node"]

    # 决策版本替代：v1 -> v2 SUPERSEDES
    dec_v1 = post("/api/ltm/entities", {
        "node_id": "biz_dec_excel_v1",
        "layer": "business", "scope_id": "business:default", "entity_type": "Decision",
        "canonical_name": "月报采用手工Excel汇总(初版)",
        "summary_md": "初版方案由项目部手工汇总 Excel 发商务部核对（已被废弃）。",
    })["node"]
    sup_res = post("/api/ltm/entities/supersede", {
        "old_node_id": dec_v1["node_id"],
        "canonical_name": "月报全面切换黔薪保自动取数(定稿)",
        "summary_md": "彻底推翻手工 Excel 汇总，统一通过黔薪保 API 自动拉取考勤与薪资并由脚本自动判定异常。",
        "reason": "手工汇总易出错且无法防篡改，改用黔薪保自动拉取",
        "session_id": "sess_e2e_01",
    })
    dec_v2 = sup_res["new_node"]

    for s, r, d, rs in [
        (biz_line["node_id"], "IN_DOMAIN", "dom_labor_root", "隶属建筑劳务行业"),
        (biz_rule["node_id"], "EXTENDS", "dom_wage_benchmark", "继承行业单价基准并细化1.3倍预警红线"),
        (proj_gy["node_id"], "PART_OF", biz_line["node_id"], "专项项目归属"),
        (proj_rpt["node_id"], "PART_OF", biz_line["node_id"], "月报流程归属"),
        (proj_gy["node_id"], "CONSTRAINED_BY", biz_rule["node_id"], "受本公司异常日薪红线约束"),
        (proj_gy["node_id"], "USES_SYSTEM", biz_sys["node_id"], "使用黔薪保拉取实名制数据"),
        (dec_v2["node_id"], "PART_OF", proj_rpt["node_id"], "月报数据源定稿决策"),
        (ep_dup["node_id"], "PART_OF", proj_gy["node_id"], "历史踩坑事件"),
        (comm_detail["node_id"], "FOLLOWS_UP", proj_gy["node_id"], "关联跟进待办"),
        (p_wang["node_id"], "OWNS", proj_gy["node_id"], "现场负责人"),
        (p_zhang["node_id"], "STAKEHOLDER_OF", proj_gy["node_id"], "终审干系人"),
        (p_zhang["node_id"], "OWNS", proj_rpt["node_id"], "月报终审人"),
        (p_zhang["node_id"], "STAKEHOLDER_OF", comm_detail["node_id"], "待办提出人"),
        (p_li["node_id"], "OWNS", biz_sys["node_id"], "系统对接负责人"),
    ]:
        post("/api/ltm/relations", {"src_id": s, "rel_type": r, "dst_id": d, "reason": rs})
    print("  OK: created business ontology + SUPERSEDES version chain")

    print("=== 5. 构建挂载式经验记忆卡 (Layer 4: Experience Case + Playbook) ===")
    exp1 = post("/api/ltm/experiences", {
        "node_id": "exp_zhang_report",
        "scope_id": "business:default",
        "title": "向张总提交劳务月报一次过审要点",
        "trigger_when": "准备向张总汇报或提交月度劳务工资核查报告前",
        "action_do": "首页先放高风险异常汇总表，并将分包商异常明细直接附在正文第 2 页，删除冗长过程铺垫。",
        "reason_why": "张总习惯先看风险与分包明细再看结论，缺明细表会直接打回重做。",
        "boundary": "仅适用于商务部终审汇报，不适用于给技术研发看的数据接口文档。",
        "verified_count": 3,
        "anchor_ids": [p_zhang["node_id"], proj_rpt["node_id"], proj_gy["node_id"]],
    })["experience"]
    exp2 = post("/api/ltm/experiences", {
        "node_id": "exp_dedup_punch",
        "scope_id": "business:default",
        "title": "考勤表导出前必须先剔除重复打卡行",
        "trigger_when": "从黔薪保或分包商导出实名制考勤数据计算工日与日薪时",
        "action_do": "按 (身份证号 + 考勤日期) 去重后再计算实发日薪，并校验单月出勤不超过 31 天。",
        "reason_why": "11月曾因重复打卡导致折算日薪偏低 30%，漏报了真实异常单价。",
        "boundary": "仅适用于按天计薪的常规工种，计件包工需按工程量核算。",
        "verified_count": 2,
        "anchor_ids": [biz_sys["node_id"], "dom_stage_attendance", ep_dup["node_id"]],
    })["experience"]
    exp3 = post("/api/ltm/experiences", {
        "node_id": "exp_rebar_rush",
        "scope_id": "business:default",
        "title": "赶工期钢筋工日薪上浮防误判",
        "trigger_when": "汛期抢工或节点赶工期间钢筋工日薪触发 1.3 倍预警时",
        "action_do": "先核查现场是否存在经项目经理签字的夜间加班/赶工单，有据可查则标为合理波动而非违规。",
        "reason_why": "赶工期钢筋工市场紧缺且含加班补贴，单看平季均价容易误报。",
        "boundary": "若无书面赶工审批单，仍按红线预警处理。",
        "verified_count": 2,
        "anchor_ids": ["dom_rebar_worker", biz_rule["node_id"]],
    })["experience"]
    print(f"  OK: created 3 anchored experiences ({exp1['node_id']}, {exp2['node_id']}, {exp3['node_id']})")

    print("=== 6. 测试本体自我生长 5 规则（蓄水池孵化 + 近义词拦截 + 待审批进化提议） ===")
    # 6a. 近义词拦截：在 business 层提议与 Project 完全重名 -> 必须被 REJECTED
    rej = post("/api/ltm/proposals", {
        "layer": "business", "kind": "NODE_LABEL", "proposed_name": "Project",
        "description": "重复的项目类型", "session_id": "sess_dup",
    })["proposal"]
    assert rej["status"] == "REJECTED", f"Expected REJECTED for duplicate type, got {rej}"
    print(f"  OK: Rule 2 blocked duplicate type -> {rej['guardrail_notes']}")

    # 6b. 合法新概念 Subcontract（分包合同）：写入 2 个候选节点 + 累计 3 会话 5 次 -> 达到 PENDING_APPROVAL（保留供用户在 3D 图谱点击批准转正！）
    cand1 = post("/api/ltm/entities", {
        "node_id": "cand_subcontract_1",
        "layer": "business", "scope_id": "business:default", "entity_type": "Subcontract",
        "canonical_name": "贵阳一期钢筋分包合同",
        "summary_md": "与鑫诚劳务签订的贵阳一期钢筋绑扎专业分包合同，约定月结 80% 进度款。",
    })["node"]
    cand2 = post("/api/ltm/entities", {
        "node_id": "cand_subcontract_2",
        "layer": "business", "scope_id": "business:default", "entity_type": "Subcontract",
        "canonical_name": "贵阳二期模板分包合同",
        "summary_md": "与宏达建筑劳务签订的二期木工支模分包合同，含实名制考勤违约条款。",
    })["node"]
    post("/api/ltm/relations", {"src_id": cand1["node_id"], "rel_type": "PART_OF", "dst_id": proj_gy["node_id"], "reason": "贵阳工地分包合同"})
    post("/api/ltm/relations", {"src_id": cand2["node_id"], "rel_type": "PART_OF", "dst_id": proj_gy["node_id"], "reason": "贵阳工地分包合同"})
    for s_idx in range(1, 5):
        prop_sub = post("/api/ltm/proposals", {
            "layer": "business", "kind": "NODE_LABEL", "proposed_name": "Subcontract",
            "description": "建筑劳务专业分包合同（具备签约/履约/结算/到期独立状态机，高频关联项目与班组）",
            "session_id": f"sess_contract_{s_idx}",
            "sample_node_id": cand1["node_id"],
        })["proposal"]
    assert prop_sub["status"] == "PENDING_APPROVAL", f"Expected PENDING_APPROVAL, got {prop_sub}"
    print(f"  OK: Subcontract proposal reached PENDING_APPROVAL ({len(prop_sub['hit_sessions'])} sessions, {prop_sub['instance_count']} instances)")

    print("=== 7. 测试 Zone B 导航目录 & 4 套安全 Cypher 模板召回 ===")
    zb = get("/api/ltm/directory")
    assert "本公司异常日薪红线" in zb["prompt"] and "张总" in zb["prompt"]
    print(f"  OK: Zone B directory generated ({len(zb['prompt'])} chars)")

    # 模板 1：别名消歧（三哥 -> 张总）+ 邻居扩散 + 交集经验卡
    r1 = post("/api/ltm/recall", {
        "entities": ["三哥", "贵阳工地"],
        "template": "entity_neighborhood",
        "max_hops": 2,
    })
    assert "per_zhangzong" in r1["resolved_seed_ids"] and "biz_proj_guiyang" in r1["resolved_seed_ids"]
    assert any(e["node_id"] == "exp_zhang_report" for e in r1["experiences"])
    print(f"  OK: Template 1 (entity_neighborhood) resolved aliases & hit {len(r1['nodes'])} nodes, {len(r1['experiences'])} experiences")

    # 模板 2：双起点最短路径桥接（<=3 跳）
    r2 = post("/api/ltm/recall", {
        "entities": ["张总", "黔薪保"],
        "template": "bridge_entities",
        "max_hops": 3,
    })
    assert len(r2["nodes"]) >= 3 and len(r2["edges"]) >= 2, f"Bridge failed: {r2}"
    print(f"  OK: Template 2 (bridge_entities) connected 张总 <-> 黔薪保 via {len(r2['edges'])} hops")

    # 模板 3：垂直继承与行业规则溯源（<=4 跳）
    r3 = post("/api/ltm/recall", {
        "entities": ["贵阳工地"],
        "template": "domain_hierarchy",
        "max_hops": 4,
    })
    node_ids_3 = {n["node_id"] for n in r3["nodes"]}
    assert "dom_wage_benchmark" in node_ids_3, f"Hierarchy missed domain rule: {node_ids_3}"
    print(f"  OK: Template 3 (domain_hierarchy) traced 贵阳工地 -> 本公司红线 -> 行业单价基准 ({len(node_ids_3)} nodes)")

    # 模板 4：Neo4j 原生 HNSW 向量经验卡检索（When 匹配）
    r4 = post("/api/ltm/recall", {
        "template": "experience_search",
        "intent_query": "考勤表里有重复打卡导致算出来的日薪偏低怎么办",
    })
    assert len(r4["experiences"]) >= 1
    assert any(e["node_id"] == "exp_dedup_punch" for e in r4["experiences"]), f"Vector exp miss: {[e['node_id'] for e in r4['experiences']]}"
    print(f"  OK: Template 4 (experience_search Neo4j HNSW) top hit -> {r4['experiences'][0]['title']}")

    print("=== 8. 验证 3D 图谱全量快照接口、插件注册与前端静态资源 ===")
    g = get("/api/ltm/graph?include_superseded=true")
    assert g["stats"]["total_nodes"] >= 18 and g["stats"]["total_links"] >= 20
    plugins = get("/plugins/managed")
    ltm_pl = next((p for p in plugins if p["key"] == "memory_long_term"), None)
    assert ltm_pl is not None and ltm_pl["enabled"], f"memory_long_term plugin missing or disabled: {ltm_pl}"

    r_js = httpx.get(f"{BASE}/static/ontology3d.js", timeout=10.0)
    assert r_js.status_code == 200 and "renderOntology3DView" in r_js.text
    r_html = httpx.get(f"{BASE}/console", timeout=10.0)
    assert r_html.status_code == 200 and 'data-p="ontology3d"' in r_html.text

    print("\n" + "=" * 64)
    print("ALL E2E TESTS PASSED! (测试数据已完整保留在 Neo4j 中)")
    print(f"  Graph Revision : #{g['revision']}")
    print(f"  Total Nodes    : {g['stats']['total_nodes']}  {json.dumps(g['stats']['by_layer'], ensure_ascii=False)}")
    print(f"  Total Links    : {g['stats']['total_links']}")
    print(f"  Pending Evolve : {g['stats']['pending_proposals']} (含 Subcontract 待审批进化提议)")
    print("  Open Console   : http://localhost:8900/console  -> 侧边栏「3D 本体图谱」")
    print("=" * 64)


if __name__ == "__main__":
    main()
