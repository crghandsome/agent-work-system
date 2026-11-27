"""模型网关（设计文档 7）：多模型目录 + fallback 链 + 预算硬限。

平台级模型目录在配置中定义；Agent 的 model 字段可指向目录中的模型 id，
网关按 fallback 链依次尝试，全部失败才抛错（由 Runtime 降级 mock）。
"""
from __future__ import annotations

from ..config import get_settings
from .audit_service import record_usage

# 平台模型目录：id → 形态（网关为 OpenAI 兼容；fallback 链按序尝试，全部失败才降级）
MODEL_CATALOG: dict[str, str] = {
    "MiniMax-M3.1-Flash": "openai",
    "MiniMax-M3": "openai",
    "MiniMax-M2.7": "openai",
    "MiniMax-M2.5": "openai",
    "qwen4-max": "qwen",
    "qwen3.8-flash": "qwen",
}


def resolve_model_endpoint(model: str = "") -> tuple[str, str, str, dict | None, int | None]:
    """根据模型 ID 解析对应的 (base_url, api_key, resolved_model, extra_body, max_tokens)。

    max_tokens=0 表示不传 max_tokens，交由服务端默认上限。
    """
    s = get_settings()
    target = (model or "").strip() or s.anthropic_model
    is_qwen = (
        (s.qwen_model and target.lower() == s.qwen_model.lower())
        or target.lower().startswith("qwen")
    )
    if is_qwen and s.qwen_base_url and s.qwen_api_key:
        return (
            s.qwen_base_url,
            s.qwen_api_key,
            target.lower(),
            {"enable_thinking": True},
            0,
        )
    return (
        s.anthropic_base_url,
        s.anthropic_auth_token,
        target,
        None,
        None,
    )


def list_available_models() -> list[dict]:
    """返回前端可选的模型列表（仅包含已配置密钥的 Provider）。"""
    s = get_settings()
    models: list[dict] = []
    if s.anthropic_base_url and s.anthropic_auth_token:
        models.append({
            "id": s.anthropic_model,
            "label": s.anthropic_model,
            "provider": "MiniMax",
            "thinking": True,
            "default": True,
        })
    if s.qwen_base_url and s.qwen_api_key:
        models.append({
            "id": s.qwen_model,
            "label": f"{s.qwen_model} · 深度思考",
            "provider": "Qwen",
            "thinking": True,
            "default": not models,
        })
        if s.qwen_model.lower() != "qwen3.8-flash":
            models.append({
                "id": "qwen3.8-flash",
                "label": "Qwen3.8-Flash · 极速思考",
                "provider": "Qwen",
                "thinking": True,
                "default": False,
            })
    if not models:
        models.append({
            "id": s.anthropic_model,
            "label": s.anthropic_model,
            "provider": "Default",
            "thinking": False,
            "default": True,
        })
    return models


class ModelGateway:
    """按 fallback 链路由 LLM 请求；token 计量到 llm 主体。"""

    def __init__(self, db=None):
        self.db = db

    def complete(self, system: str, messages: list[dict], *, model: str = "",
                 budget_tokens: int | None = None) -> tuple[str, dict, str]:
        """返回 (text, usage, used_model)。"""
        from ..providers.llm import GatewayUnavailableError, OpenAICompatLLM

        s = get_settings()
        requested = (model or "").strip() or s.anthropic_model
        # 请求模型优先，其余已配置模型作为 fallback
        fallbacks = [m for m in MODEL_CATALOG if m != requested and MODEL_CATALOG[m] == "openai"]
        chain = [requested] + fallbacks
        last_err: Exception | None = None
        broken_hosts: set[str] = set()
        for mid in chain:
            base_url, api_key, resolved_mid, extra_body, max_tokens = resolve_model_endpoint(mid)
            if not api_key or not base_url or base_url in broken_hosts:
                continue
            try:
                llm = OpenAICompatLLM(
                    base_url, api_key, resolved_mid,
                    extra_body=extra_body, max_tokens=max_tokens,
                )
                text, usage = llm.complete(system, messages)
                if budget_tokens and (usage.get("output_tokens", 0) > budget_tokens):
                    raise RuntimeError(f"输出 {usage.get('output_tokens')} 超预算 {budget_tokens}")
                if self.db is not None:
                    record_usage(self.db, "llm", "llm_token", input_tokens=usage.get("input_tokens", 0),
                                 output_tokens=usage.get("output_tokens", 0))
                return text, usage, resolved_mid
            except GatewayUnavailableError as exc:
                # 同一网关不可用时熔断该网关，但不影响不同网关的 fallback
                broken_hosts.add(base_url)
                last_err = exc
                continue
            except Exception as exc:  # noqa: BLE001 — 单模型失效可继续下一个
                last_err = exc
                continue
        # 网关不可用：不再返回 mock 伪回答（避免 [mock-llm] 文本泄漏给用户）
        return "模型服务当前不可用（网关返回错误或限流），请稍后重试。", {}, \
            f"unavailable(all_failed: {last_err})" if last_err else "unavailable(no-gateway)"
