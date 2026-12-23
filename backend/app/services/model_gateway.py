"""模型网关（设计文档 7）：多模型目录 + fallback 链 + 预算硬限。

平台级模型目录在配置中定义；Agent 的 model 字段可指向目录中的模型 id，
网关按 fallback 链依次尝试，全部失败才抛错（由 Runtime 降级 mock）。
"""
from __future__ import annotations

import re
import time
from urllib.parse import urlparse
import httpx

from ..config import get_settings
from .audit_service import record_usage

_QWEN_37_TO_40_RE = re.compile(r"^qwen(?:3\.[7-9]|4(?:\.0)?)(?:-|$)", re.I)
_SNAPSHOT_SUFFIX_RE = re.compile(r"(?:-\d{4}-\d{2}-\d{2}|-\d{4}|-preview)$", re.I)
_NON_CHAT_KW = ("embedding", "rerank", "realtime", "livetranslate", "image", "audio")


def _is_qwen_37_to_40_release(mid: str) -> bool:
    """百炼千问 3.7 ~ 4.0 正式版对话模型（剔除 preview、日期快照及非对话模态）。"""
    low = (mid or "").strip().lower()
    if not _QWEN_37_TO_40_RE.match(low):
        return False
    if _SNAPSHOT_SUFFIX_RE.search(low):
        return False
    return not any(k in low for k in _NON_CHAT_KW)


def _is_minimax_release(mid: str) -> bool:
    """MiniMax 网关仅保留 MiniMax-* 正式系列（剔除早期 abab 旧代模型）。"""
    return (mid or "").strip().lower().startswith("minimax-")

# 平台模型目录：id → 形态（fallback 链兜底用）
MODEL_CATALOG: dict[str, str] = {
    "MiniMax-M3.1-Flash": "openai",
    "MiniMax-M3": "openai",
    "MiniMax-M2.7": "openai",
    "MiniMax-M2.5": "openai",
    "qwen4-max": "qwen",
    "qwen3.8-flash": "qwen",
}

# 动态拉取缓存（5 分钟 TTL）：保存网关与 DSH 插件返回的可用模型及其归属 provider
_MODELS_CACHE_TTL = 300.0
_models_cache_at: float = 0.0
_models_cache_list: list[dict] = []
_model_provider_map: dict[str, str] = {}


def invalidate_models_cache() -> None:
    """在插件启停/安装/卸载或刷新目录时清空模型列表缓存。"""
    global _models_cache_at
    _models_cache_at = 0.0


def _fetch_endpoint_models(base_url: str, api_key: str) -> list[str]:
    if not base_url or not api_key:
        return []
    try:
        r = httpx.get(
            f"{base_url.rstrip('/')}/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=10,
        )
        r.raise_for_status()
        data = r.json()
        items = data.get("data", data) if isinstance(data, dict) else data
        if not isinstance(items, list):
            return []
        ids = []
        for x in items:
            mid = x.get("id") if isinstance(x, dict) else (x if isinstance(x, str) else "")
            if mid and mid not in ids:
                ids.append(mid)
        return ids
    except Exception:
        return []


def _host_hint(url: str) -> str:
    try:
        return urlparse((url or "").strip()).netloc
    except Exception:
        return ""


def _refresh_models_cache(force: bool = False) -> list[dict]:
    global _models_cache_at, _models_cache_list, _model_provider_map
    now = time.monotonic()
    if not force and _models_cache_list and (now - _models_cache_at) < _MODELS_CACHE_TTL:
        return _models_cache_list

    s = get_settings()
    primary_ids = _fetch_endpoint_models(s.anthropic_base_url, s.anthropic_auth_token)
    qwen_ids = _fetch_endpoint_models(s.qwen_base_url, s.qwen_api_key)

    # 主网关仅保留 MiniMax-* 系列（剔除 abab 旧代模型）
    primary_ids = [m for m in primary_ids if _is_minimax_release(m)]
    if not primary_ids and s.anthropic_base_url and s.anthropic_auth_token:
        primary_ids = [s.anthropic_model]
    # 百炼网关仅保留千问 3.7 ~ 4.0 正式版对话模型
    qwen_ids = [m for m in qwen_ids if _is_qwen_37_to_40_release(m)]
    if not qwen_ids and s.qwen_base_url and s.qwen_api_key:
        qwen_ids = [s.qwen_model, "qwen3.8-flash"]

    prov_map: dict[str, str] = {}
    entries: list[dict] = []
    seen: set[str] = set()

    def _add(
        mid: str,
        provider_key: str,
        tag: str,
        *,
        is_default: bool = False,
        source_type: str = "gateway",
        source_hint: str = "",
    ):
        if not mid or mid in seen:
            return
        seen.add(mid)
        prov_map[mid] = provider_key
        prov_map[mid.lower()] = provider_key
        entries.append({
            "id": mid,
            "label": mid,
            "provider": tag,
            "api_source": tag,
            "source_type": source_type,
            "api_endpoint": source_hint,
            "thinking": mid.lower().startswith("qwen") or mid.startswith("MiniMax"),
            "default": is_default,
        })

    # 按 API 来源连续分组归档：MiniMax -> 百炼 -> 启用的 DSH 插件
    if s.anthropic_base_url and s.anthropic_auth_token:
        mm_hint = _host_hint(s.anthropic_base_url)
        if s.anthropic_model:
            _add(s.anthropic_model, "primary", "MiniMax", is_default=True, source_type="gateway", source_hint=mm_hint)
        for mid in sorted(primary_ids, key=str.lower):
            _add(mid, "primary", "MiniMax", source_type="gateway", source_hint=mm_hint)

    if s.qwen_base_url and s.qwen_api_key:
        qw_hint = _host_hint(s.qwen_base_url)
        for pinned in (s.qwen_model, "qwen3.8-flash"):
            if pinned and (pinned in qwen_ids or not qwen_ids):
                _add(pinned, "qwen", "百炼", is_default=(not entries), source_type="gateway", source_hint=qw_hint)
        for mid in sorted(qwen_ids, key=str.lower):
            _add(mid, "qwen", "百炼", source_type="gateway", source_hint=qw_hint)

    # 追加全局启用的 DSH Model Provider 插件注册的模型（如 dsh-connect-workbuddy 等）
    try:
        from . import plugin_runtime_client

        plugin_models = plugin_runtime_client.list_llm_models()
        grouped_plugin_models: dict[str, list[dict]] = {}
        for pm in plugin_models:
            provider_label = str(pm.get("provider_label") or pm.get("provider") or "DSH 插件")
            grouped_plugin_models.setdefault(provider_label, []).append(pm)

        for provider_label, items in grouped_plugin_models.items():
            for pm in items:
                pmid = str(pm.get("id") or "").strip()
                raw_id = str(pm.get("raw_id") or "").strip()
                if not pmid or pmid in seen:
                    continue
                seen.add(pmid)
                prov_map[pmid] = f"dsh_plugin:{pmid}"
                prov_map[pmid.lower()] = f"dsh_plugin:{pmid}"
                if raw_id and raw_id not in prov_map:
                    prov_map[raw_id] = f"dsh_plugin:{pmid}"
                    prov_map[raw_id.lower()] = f"dsh_plugin:{pmid}"
                badge = pm.get("badge")
                badge_txt = badge.get("text") if isinstance(badge, dict) else ""
                base_label = str(pm.get("label") or raw_id or pmid)
                label = f"{base_label} · {badge_txt}" if badge_txt else base_label
                plugin_key = str(pm.get("plugin_key") or "")
                entries.append({
                    "id": pmid,
                    "label": label,
                    "provider": provider_label,
                    "api_source": provider_label,
                    "source_type": "plugin",
                    "api_endpoint": f"plugin:{plugin_key}" if plugin_key else "dsh-plugin",
                    "plugin_key": plugin_key,
                    "thinking": bool(pm.get("reasoning", False)),
                    "context_window": pm.get("context_window") or 0,
                    "input_modalities": pm.get("input_modalities") or ["text"],
                    "default": (not entries),
                })
    except Exception:
        pass

    if not entries:
        _add(
            s.anthropic_model,
            "primary",
            "Default",
            is_default=True,
            source_type="gateway",
            source_hint=_host_hint(s.anthropic_base_url),
        )

    _model_provider_map = prov_map
    _models_cache_list = entries
    _models_cache_at = now
    return entries


def is_plugin_model(model: str = "") -> bool:
    target = (model or "").strip()
    if not target:
        return False
    if not _model_provider_map:
        _refresh_models_cache()
    prov = _model_provider_map.get(target) or _model_provider_map.get(target.lower()) or ""
    return prov.startswith("dsh_plugin:") or "/" in target


def resolve_model_endpoint(model: str = "") -> tuple[str, str, str, dict | None, int | None]:
    """根据模型 ID 解析对应的 (base_url, api_key, resolved_model, extra_body, max_tokens)。

    max_tokens=0 表示不传 max_tokens，交由服务端默认上限。
    """
    s = get_settings()
    target = (model or "").strip() or s.anthropic_model
    if not _model_provider_map:
        _refresh_models_cache()

    prov = _model_provider_map.get(target) or _model_provider_map.get(target.lower())
    if (prov and prov.startswith("dsh_plugin:")) or ("/" in target and prov is None):
        plugin_mid = prov.split(":", 1)[1] if prov and prov.startswith("dsh_plugin:") else target
        rt_url = (s.plugin_runtime_url or "http://plugin-runtime:8095").rstrip("/")
        return (
            f"{rt_url}/llm/v1",
            "dsh-plugin-runtime",
            plugin_mid,
            None,
            0,
        )
    is_qwen_host = (
        prov == "qwen"
        or (prov is None and (
            (s.qwen_model and target.lower() == s.qwen_model.lower())
            or target.lower().startswith("qwen")
        ))
    )
    if is_qwen_host and s.qwen_base_url and s.qwen_api_key:
        # 仅 Qwen 文本推理模型开启 enable_thinking，避免百炼上的其他模型或非对话模型拒收该参数
        low = target.lower()
        resolved = low if low.startswith("qwen") else target
        enable_think = (
            low.startswith("qwen")
            and not any(k in low for k in ("image", "audio", "embedding", "rerank", "mt-", "omni", "realtime"))
        )
        return (
            s.qwen_base_url,
            s.qwen_api_key,
            resolved,
            {"enable_thinking": True} if enable_think else None,
            0,
        )
    return (
        s.anthropic_base_url,
        s.anthropic_auth_token,
        target,
        None,
        None,
    )


def list_available_models(force_refresh: bool = False) -> list[dict]:
    """返回两个已配置网关的全部可用模型列表（带缓存）。"""
    return _refresh_models_cache(force=force_refresh)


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
        explicit_plugin = is_plugin_model(requested)
        # 若显式选择了 DSH 插件模型，只请求该模型通道（不静默偷换为其他网关模型）
        fallbacks = [] if explicit_plugin else [
            m for m in MODEL_CATALOG if m != requested and MODEL_CATALOG[m] == "openai"
        ]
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
                broken_hosts.add(base_url)
                last_err = exc
                continue
            except Exception as exc:  # noqa: BLE001 — 单模型失效可继续下一个
                last_err = exc
                continue
        if explicit_plugin and last_err:
            return f"DSH 插件模型「{requested}」调用失败：{last_err}", {}, f"plugin_error:{last_err}"
        # 网关不可用：不再返回 mock 伪回答（避免 [mock-llm] 文本泄漏给用户）
        return "模型服务当前不可用（网关返回错误或限流），请稍后重试。", {}, \
            f"unavailable(all_failed: {last_err})" if last_err else "unavailable(no-gateway)"
