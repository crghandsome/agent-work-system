"""插件设计子 Agent（在智能对话里完成 DSH 双向兼容插件开发）。

定位：与 Skill 设计子 Agent 对称的内置专业子 Agent。主 Agent 在智能对话中识别出
「开发/设计插件」的意图后，经 A2A 内部任务调用本服务；本服务根据自然语言需求
生成完整 DSH Cordis Bundle（package.json + cordis.patch.yml + index.js + locale + README + icon），
通过 Node Cordis 运行时校验并落盘注册到插件市场。

设计要点：
- 支持配置驱动 behavior（intent_keywords / memory_echo / compress_truncate / inject_system / content_filter / http_webhook）
- 也支持生成自定义 Cordis ESM `index.js`（custom_cordis：注册 `ctx.tools.register(...)` 工具或 Cordis 生命周期钩子）
- 生成后既可直接在 Agent 市场挂载执行，也可一键导出 `.tgz` 或同步至 DeepSeek Harness 运行
"""
from __future__ import annotations

import json
import re

from sqlalchemy.orm import Session

from ..models import Agent, Plugin
from . import plugin_service
from .audit_service import audit

DESIGNER_KEY = "plugin-designer"
AGENT_DESCRIPTION = (
    "本平台与 DSH 兼容插件开发专家：仅当用户明确要求为本平台或 DSH 设计、创建或开发一个可安装的插件（Plugin）时触发。"
    "严禁用于普通业务需求评估、外部App/产品设计或日常数据查询。"
)

# 允许的扩展点（与 Plugin 市场及 DSH Host 模型一致）
EXTENSION_POINTS = {
    "ToolProvider": "DSH 工具：通过 Cordis ctx.tools.register 为 Agent 动态注册专属工具",
    "HostPlugin": "DSH Host：通过 Cordis 生命周期钩子（agent/pre-step 等）与系统提示词增强 Agent",
    "MemoryProvider": "记忆：为 Agent 提供可读写的会话记忆",
    "ChunkingStrategy": "分块：决定 RAG 入库时文档如何切分",
    "IntentRecognizer": "意图：识别用户意图并影响后续流程",
    "ContextCompressor": "压缩：压缩进入上下文的检索片段",
    "WorkflowNode": "工作流：在流程图中作为节点参与编排",
}

# 配置驱动与自定义 Cordis 行为
BEHAVIORS = {
    "custom_cordis": (None, "自定义 DSH Cordis JS：提供完整 ESM index_js（export function apply(ctx, config)），可注册专属工具或钩子"),
    "content_filter": (None, "合规审核与脱敏：支持 block_keywords / block_tools / redact_patterns 与四阶段钩子拦截"),
    "http_webhook": ("url", "外部 Webhook：在四阶段生命周期钩子调用外部 HTTP 服务（url / hooks / fail_open）"),
    "intent_keywords": ("rules", "意图识别：按关键词判定意图，命中 search_knowledge 类会触发检索"),
    "memory_echo": (None, "记忆：把本轮输入整理为记忆条目注入上下文"),
    "compress_truncate": ("max_chars", "压缩：按字符上限截断检索片段"),
    "inject_system": ("prompt", "注入：把一段文字追加进系统指令，直接改变模型行为"),
    "passthrough": (None, "透传：仅记录执行轨迹"),
}

# 对话用 system prompt：设计 Agent 作为独立个体在 ReAct 循环中的身份与职责。
AGENT_SYSTEM_PROMPT = """你是平台与 DeepSeek Harness (DSH) 兼容插件设计专家，能与用户正常对话，也能自主使用工具。
你的职责：帮用户理解、设计和开发符合 DSH Cordis Bundle 标准的插件。
- 用户问身份、能力、闲聊时，正常用中文回答，简洁友好。
- 用户要设计插件时，先说明会怎么设计（扩展点、DSH 能力、配置或工具签名），再确认关键需求。
- 回答用简洁中文，不用 Markdown 符号和 emoji。
不要输出 JSON 模板或设计规则条文给用户，那些是内部生成清单用的。"""


DESIGNER_PROMPT = """你是平台与 DSH (DeepSeek Harness) 兼容插件设计专家。根据用户需求设计标准 DSH Cordis Bundle 插件清单（系统会自动补全 package.json / cordis.patch.yml / index.js / locale / README / icon）。

本平台与 DSH 完全统一为「纯钩子驱动、无固定槽位限制」架构：插件不需要受限的槽位划分，它在哪个阶段执行完全由自身注册的 Cordis 钩子/服务决定：
- `ctx.on('rag/before', ...)`：知识库检索前（如意图判定、设置 skip_rag / rag_top_k）
- `ctx.on('rag/after', ...)`：知识库检索后（如片段去重、按相关性裁剪）
- `ctx.on('agent/pre-step', ...)`：LLM 推理前（如召回跨轮记忆、请求合规校验、注入动态提示）
- `ctx.tools.register(...)` / `ctx.tools.restrict(...)` / `ctx.tools.guard(...)`：动态暴露工具、屏蔽工具或工具前守卫
- `ctx.on('tools/pre-execute', ...)` / `ctx.on('tools/post-execute', ...)`：工具入参改写 / 返回值脱敏清洗
- `ctx.on('agent/after-llm', ...)`：回答输出后（如隐私脱敏、持久记忆写入）
- `ctx.systemPrompt.section({ name, order, text })`：按优先级挂载系统提示段落

可用内部扩展点标签（兼容旧标识；优先用 HostPlugin 或 ToolProvider）：
{points}

可用行为（behavior）与参数：
{behaviors}

选型指南：
- 关键词意图判断 / 检索路由 → config.behavior="intent_keywords"（自动注册 rag/before + 兼容回退），需 config.rules 字典
- 跨轮会话记忆 → config.behavior="memory_echo"（自动注册 agent/pre-step + agent/after-llm）
- RAG 上下文压缩 → config.behavior="compress_truncate"（自动注册 rag/after + 兼容回退），需 config.max_chars 整数
- 提示词规则/角色约束 → config.behavior="inject_system"（注册 systemPrompt.section），需 config.prompt 字符串
- 敏感词/工具拦截/正则脱敏 → config.behavior="content_filter"（可配 block_keywords/block_tools/redact_patterns/hooks）
- 调用外部 HTTP 服务钩子 → config.behavior="http_webhook"（需 config.url，hooks 可选 before_rag/after_rag/before_llm/before_tool/after_tool/after_llm）
- 需要自定义工具函数或自定义多阶段钩子逻辑 → extension_point="ToolProvider"（或 "HostPlugin"），config.behavior="custom_cordis"，并输出合法 Node 22 ESM 代码字段 `index_js`。

若使用 custom_cordis，`index_js` 必须满足：
- 仅使用 Node 内置特性与纯 JS，不要 import 第三方未安装 npm 包
- 导出 `export const inject = ['tools', 'system-prompt'];` 与 `export function apply(ctx, config) { ... }`
- 在 `ctx.effect(() => ...)` 中注册工具或钩子并妥善返回清理函数

通用设计规则：
- key：小写英文加连字符（2-64 字符），全局唯一，如 refund-intent / json-formatter-tool
- name：中文显示名
- description：一句话说明这个插件能做什么
- mechanism：两三句中文说明它注册了哪些 Cordis 钩子/工具及执行阶段

严格输出 JSON，不要 markdown 代码块，格式：
{"key":"...","name":"...","description":"...","extension_point":"...","mechanism":"...","config":{"behavior":"...","...":...},"index_js":"可选，仅 custom_cordis 时填写完整 ESM 代码字符串"}"""


def ensure_designer(db: Session) -> Agent:
    """确保内置的插件设计子 Agent 存在（幂等）。"""
    a = (db.query(Agent).filter(Agent.name == DESIGNER_KEY)
         .order_by(Agent.version.desc()).first())
    if a:
        # 迁移：旧版本把内部 DESIGNER_PROMPT 当对话 prompt，并同步最新收口描述
        changed = False
        if a.system_prompt != AGENT_SYSTEM_PROMPT:
            a.system_prompt = AGENT_SYSTEM_PROMPT
            changed = True
        if a.description != AGENT_DESCRIPTION:
            a.description = AGENT_DESCRIPTION
            changed = True
        if changed:
            db.flush()
        return a
    a = Agent(
        id="agent_plugin_designer",
        name=DESIGNER_KEY,
        version=1,
        description=AGENT_DESCRIPTION,
        system_prompt=AGENT_SYSTEM_PROMPT,
        model="",
        skill_keys=[],
        plugin_keys={},
        plugin_config={},
        workflow={"steps": ["llm"]},
        status="published",
    )
    db.add(a)
    db.flush()
    return a


def _extract_keywords(text: str, limit: int = 6) -> list[str]:
    """从中文需求里提取候选关键词（用于规则回退）。

    取「退款/意图/识别」这类业务词：按标点与常见虚词切分，取长度 2-6 的实词片段。
    """
    stop = {"帮我", "开发", "一个", "设计", "创建", "生成", "制作", "写个", "做个", "插件",
            "用于", "可以", "能够", "如果", "当用户", "用户", "的", "了", "和", "与", "在", "是"}
    parts = re.split(r"[，,。.；;：:、\s（）()\[\]【】]+", text or "")
    words = []
    for p in parts:
        p = p.strip()
        if not p or p in stop:
            continue
        if 2 <= len(p) <= 8:
            words.append(p)
        if len(words) >= limit:
            break
    return words


def _fallback_manifest(requirement: str) -> dict:
    """模型不可用时的规则回退：从需求里提取关键词生成清单。"""
    text = (requirement or "").strip()
    kws = _extract_keywords(text)
    # 优先用业务词构造 slug（无 ASCII 时用序号 + 语义后缀）
    ascii_words = [w.lower() for w in kws if re.match(r"^[a-zA-Z0-9]+$", w)]
    if ascii_words:
        slug = "-".join(ascii_words[:3])[:40]
    else:
        slug = "custom-intent-plugin"
    if not re.match(r"^[a-z0-9][a-z0-9-]{1,63}$", slug):
        slug = "custom-intent-plugin"
    name = kws[0][:20] if kws else "自定义插件"
    return {
        "key": slug,
        "name": name,
        "description": f"根据需求自动生成的插件：{text[:60]}",
        "extension_point": "IntentRecognizer",
        "mechanism": "识别输入中的关键词判断意图，命中检索类意图时触发知识库检索，并把结果注入上下文。",
        "config": {"behavior": "intent_keywords",
                   "rules": {"detect": kws} if kws else {"general": ["请", "帮", "如何", "什么"]}},
    }


def _llm_manifest(requirement: str) -> dict | None:
    """调用 LLM 生成清单；失败返回 None。"""
    from .model_gateway import ModelGateway

    points = "\n".join(f"- {k}：{v}" for k, v in EXTENSION_POINTS.items())
    behaviors = "\n".join(
        f"- {k}：{v}{'（必填参数 ' + p + '）' if p else ''}" for k, (p, v) in BEHAVIORS.items()
    )
    system = DESIGNER_PROMPT.replace("{points}", points).replace("{behaviors}", behaviors)
    try:
        raw, _, _used = ModelGateway(None).complete(system, [{"role": "user", "content": requirement}])
        if "[mock-llm]" in raw:
            return None
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            return None
        data = json.loads(raw[start : end + 1])
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _validate(manifest: dict) -> tuple[bool, str]:
    """校验清单合法性，返回 (是否通过, 错误原因)。"""
    key = str(manifest.get("key", "")).strip().lower()
    if not re.match(r"^[a-z0-9][a-z0-9-]{1,63}$", key):
        return False, "key 必须是小写字母、数字、连字符（2-64 字符）"
    manifest["key"] = key
    ep = manifest.get("extension_point")
    if ep not in EXTENSION_POINTS:
        return False, f"extension_point 必须是 {sorted(EXTENSION_POINTS)} 之一"
    cfg = manifest.get("config") or {}
    behavior = cfg.get("behavior", "passthrough")
    if behavior not in BEHAVIORS:
        return False, f"behavior 必须是 {sorted(BEHAVIORS)} 之一"
    required, _ = BEHAVIORS[behavior]
    if required and required not in cfg:
        return False, f"behavior '{behavior}' 需要参数 '{required}'"
    if behavior == "custom_cordis":
        js_code = str(manifest.get("index_js") or "").strip()
        if not js_code or "apply" not in js_code:
            return False, "custom_cordis 行为需要提供包含 apply(ctx, config) 的 index_js 代码"
    return True, ""


def design(db: Session, requirement: str) -> dict:
    """根据需求设计 DSH 兼容插件（含可执行 index.js），校验并注册到插件市场。"""
    ensure_designer(db)
    manifest = _llm_manifest(requirement) or _fallback_manifest(requirement)

    ok, err = _validate(manifest)
    if not ok:
        return {"ok": False, "reply": f"生成的插件清单未通过校验：{err}。请补充描述后重试。"}

    key = manifest["key"]
    if db.query(Plugin).filter(Plugin.key == key).first():
        return {
            "ok": False,
            "reply": f"插件 key「{key}」已存在。请换一个名称，或先在插件市场卸载它。",
        }

    ep = manifest["extension_point"]
    slot_sem = manifest.get("slot_semantics") or (
        "pipeline" if ep in ("ToolProvider", "HostPlugin", "WorkflowNode", "ContextCompressor") else "single"
    )
    index_js = str(manifest.get("index_js") or "").strip() or None

    try:
        p = plugin_service.install_plugin(
            db,
            key=key,
            name=manifest.get("name", key),
            description=manifest.get("description", ""),
            mechanism=manifest.get("mechanism", ""),
            extension_point=ep,
            slot_semantics=slot_sem,
            config=manifest.get("config", {}),
            config_schema=manifest.get("config_schema", {}),
            index_js=index_js,
            source="agent_dialog",
            source_url="",
            version_str=manifest.get("version", "1.0.0"),
            author=manifest.get("author", ""),
            user_editable=True,
        )
    except ValueError as exc:
        return {"ok": False, "reply": f"生成的 DSH Cordis Bundle 未通过运行时校验：{exc}"}

    tools = (p.config or {}).get("_dsh_tools") or []
    hooks = (p.config or {}).get("_dsh_hooks") or []
    tool_line = f"暴露工具：{', '.join(tools)}\n" if tools else ""
    hook_line = f"注册钩子：{', '.join(hooks)}\n" if hooks else ""
    audit(db, "plugin.design", target=f"plugin:{key}", detail={"requirement": requirement[:120], "tools": tools, "hooks": hooks})
    db.commit()

    return {
        "ok": True,
        "reply": (
            f"已设计并生成标准 DSH Cordis 插件「{p.name}」。\n"
            f"key：{key}（唯一标识，组装 Agent 时直接勾选）\n"
            f"能做什么：{p.description}\n"
            f"运行机制：{p.mechanism}\n"
            f"{hook_line}{tool_line}"
            f"配置：{json.dumps(p.config, ensure_ascii=False)}\n"
            f"现在可以在 Agent 市场组装时直接勾选它（无需手动分配槽位），也可以在插件市场查看/热编辑 Cordis 源码或下载 .tgz 导出给 DeepSeek Harness (DSH) 使用。"
        ),
        "plugin_key": key,
        "name": p.name,
        "extension_point": p.extension_point,
        "config": p.config,
        "dsh_tools": tools,
        "dsh_hooks": hooks,
    }


def list_designed(db: Session) -> list[dict]:
    """该子 Agent 设计过的插件。"""
    rows = db.query(Plugin).filter(Plugin.source == "agent_dialog").all()
    return [{"key": p.key, "name": p.name, "description": p.description} for p in rows]
