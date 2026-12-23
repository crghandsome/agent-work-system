"""Agent 组装服务：纯 DSH 无槽位组装 + 依赖锁定校验。"""
from __future__ import annotations

from sqlalchemy.orm import Session

from ..models import Agent, Plugin, Skill, new_id
from ..plugins.builtin import PLUGIN_REGISTRY, WorkflowRunner

# 兼容旧调用的元数据映射（不再限制槽位互斥或扩展点匹配；插件运行阶段完全由 Cordis 钩子自决定）
SLOTS: dict[str, str] = {
    "memory": "MemoryProvider",
    "intent": "IntentRecognizer",
    "compress": "ContextCompressor",
    "workflow": "WorkflowNode",
    "tool": "ToolProvider",
    "host": "HostPlugin",
}


def normalize_plugin_keys(raw: dict[str, str] | list[str] | None) -> dict[str, str]:
    """统一将 list[str] / dict[str, str] 归一为有序 dict[slot_or_key, key]。"""
    if isinstance(raw, list):
        return {str(k): str(k) for k in raw if k}
    if isinstance(raw, dict):
        return {str(s): str(k) for s, k in raw.items() if k}
    return {}


class AssemblyValidationError(ValueError):
    def __init__(self, rule: str, message: str):
        self.rule = rule
        self.message = message
        super().__init__(f"[{rule}] {message}")


def validate_assembly(
    db: Session,
    *,
    skill_keys: list[str],
    plugin_keys: dict[str, str] | list[str],
) -> list[dict]:
    """纯 DSH 依赖校验：校验引用的插件均存在且启用，不再强加槽位类型或数量限制。"""
    warnings: list[dict] = []
    norm = normalize_plugin_keys(plugin_keys)
    seen_keys: set[str] = set()

    for key in norm.values():
        if key in seen_keys:
            continue
        seen_keys.add(key)
        plugin = db.query(Plugin).filter(Plugin.key == key, Plugin.enabled.is_(True)).first()
        if plugin is None:
            raise AssemblyValidationError("dependency-missing", f"引用的插件 '{key}' 不存在或已禁用")
        if (plugin.config or {}).get("_dsh_kind") == "ui-only" or plugin.extension_point == "ClientUI":
            warnings.append({
                "rule": "ui-only-plugin",
                "message": f"插件 '{key}' 为纯 DSH 客户端 UI 插件，在后端 Agent 运行时不会执行逻辑",
            })

    for key in skill_keys:
        skill = db.query(Skill).filter(Skill.name == key, Skill.status == "published").first()
        if skill is None:
            raise AssemblyValidationError("dependency-locked", f"引用的 Skill '{key}' 不存在或未发布（依赖锁定失败）")

    return warnings


def create_agent(db: Session, *, name: str, description: str, system_prompt: str, model: str,
                 skill_keys: list[str], plugin_keys: dict[str, str] | list[str], plugin_config: dict,
                 tool_keys: list[str] | None = None,
                 workflow: dict | None = None, eval_set: list[dict] | None = None,
                 forked_from: str = "", is_orchestrator: bool = False,
                 sub_agents: list[str] | None = None) -> tuple[Agent, list[dict]]:
    norm_pk = normalize_plugin_keys(plugin_keys)
    warnings = validate_assembly(db, skill_keys=skill_keys, plugin_keys=norm_pk)
    # 编排型校验：允许零子 Agent（纯通用主 Agent——自答一切，仅在匹配时委托）；子不能是编排型（一层编排，防递归）
    sub_agents = sub_agents or []
    for sub in sub_agents:
        sub_agent = (db.query(Agent).filter(Agent.name == sub, Agent.status == "published")
                     .order_by(Agent.version.desc()).first())
        if sub_agent is None:
            raise AssemblyValidationError("sub-agent-missing", f"子 Agent '{sub}' 不存在或未发布")
        if sub_agent.is_orchestrator:
            raise AssemblyValidationError("sub-agent-orchestrator", "子 Agent 不能是编排型（不支持嵌套编排）")
    wf_errors = WorkflowRunner.validate(workflow or {})
    if wf_errors:
        raise AssemblyValidationError("workflow-invalid", "; ".join(wf_errors))
    for key in norm_pk.values():
        if key in PLUGIN_REGISTRY:
            continue
        p = db.query(Plugin).filter(Plugin.key == key, Plugin.enabled.is_(True)).first()
        if p is None:
            raise AssemblyValidationError("dependency-locked", f"插件 '{key}' 不存在或已禁用")
    eval_set = eval_set or []
    for case in eval_set:
        if not isinstance(case, dict) or "input" not in case:
            raise AssemblyValidationError("eval-invalid", f"评测用例缺少 input 字段: {case}")

    latest = (
        db.query(Agent)
        .filter(Agent.name == name)
        .order_by(Agent.version.desc())
        .first()
    )
    version = (latest.version + 1) if latest else 1
    agent = Agent(
        id=new_id("agent"),
        name=name,
        version=version,
        description=description,
        system_prompt=system_prompt,
        model=model,
        skill_keys=skill_keys,
        tool_keys=list(tool_keys or []),
        plugin_keys=norm_pk,
        plugin_config=plugin_config,
        workflow=workflow or {},
        eval_set=eval_set,
        forked_from=forked_from,
        is_orchestrator=is_orchestrator,
        sub_agents=sub_agents,
        status="published",
    )
    db.add(agent)
    db.flush()
    return agent, warnings
