"""独立代码执行沙箱客户端（默认对接 code-sandbox Sidecar，预留多 Provider 扩展口）。"""
from __future__ import annotations

import socket
import time
import urllib.parse
from typing import Any

import httpx

from ..config import get_settings

_IP_CACHE: tuple[float, set[str]] = (0.0, set())
_IP_CACHE_TTL = 30.0


def _sandbox_host() -> str:
    url = (get_settings().sandbox_url or "").strip()
    if not url:
        return ""
    try:
        return (urllib.parse.urlparse(url).hostname or "").strip()
    except Exception:
        return ""


def get_sandbox_ips() -> set[str]:
    """解析并缓存沙箱容器 IP，供 API 入站中间件拒绝来自沙箱网段的反向连接。"""
    global _IP_CACHE
    now = time.monotonic()
    if now - _IP_CACHE[0] < _IP_CACHE_TTL and _IP_CACHE[1]:
        return _IP_CACHE[1]
    host = _sandbox_host()
    if not host or host in ("127.0.0.1", "localhost", "::1"):
        _IP_CACHE = (now, set())
        return set()
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(host, None):
            ip = info[4][0]
            if ip:
                ips.add(ip)
    except Exception:
        pass
    _IP_CACHE = (now, ips)
    return ips


def health(timeout: float = 2.5) -> dict[str, Any]:
    s = get_settings()
    if not s.sandbox_enabled:
        return {"ok": False, "enabled": False, "provider": s.sandbox_provider, "reason": "disabled"}
    if s.sandbox_provider != "local_docker":
        return {"ok": False, "enabled": True, "provider": s.sandbox_provider, "reason": "unsupported_provider"}
    url = f"{s.sandbox_url.rstrip('/')}/health"
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            r = client.get(url)
            r.raise_for_status()
            data = r.json()
            return {"ok": bool(data.get("ok")), "enabled": True, "provider": s.sandbox_provider, **data}
    except Exception as exc:
        return {
            "ok": False,
            "enabled": True,
            "provider": s.sandbox_provider,
            "error": f"{type(exc).__name__}: {exc}",
        }


def execute_python(
    code: str,
    *,
    input_files: list[dict[str, str]] | None = None,
    timeout: int | None = None,
) -> dict[str, Any]:
    """在隔离沙箱中执行一段 Python 代码，返回执行结果与产物文件。"""
    s = get_settings()
    if not s.sandbox_enabled:
        return {
            "ok": False,
            "exit_code": -1,
            "timed_out": False,
            "duration_ms": 0,
            "stdout": "",
            "stderr": "代码执行沙箱未启用（AWS_SANDBOX_ENABLED=false）",
            "output_files": [],
        }
    if s.sandbox_provider != "local_docker":
        return {
            "ok": False,
            "exit_code": -1,
            "timed_out": False,
            "duration_ms": 0,
            "stdout": "",
            "stderr": f"当前未实现的沙箱 Provider: {s.sandbox_provider}",
            "output_files": [],
        }

    eff_timeout = max(1, min(120, int(timeout or s.sandbox_timeout or 30)))
    url = f"{s.sandbox_url.rstrip('/')}/execute"
    payload = {
        "code": code,
        "timeout": eff_timeout,
        "input_files": input_files or [],
    }
    try:
        with httpx.Client(timeout=float(eff_timeout + 15), trust_env=False) as client:
            r = client.post(url, json=payload)
            if r.status_code >= 400:
                return {
                    "ok": False,
                    "exit_code": -1,
                    "timed_out": False,
                    "duration_ms": 0,
                    "stdout": "",
                    "stderr": f"沙箱请求被拒绝 (HTTP {r.status_code}): {r.text[:1000]}",
                    "output_files": [],
                }
            return r.json()
    except httpx.TimeoutException:
        return {
            "ok": False,
            "exit_code": 124,
            "timed_out": True,
            "duration_ms": eff_timeout * 1000,
            "stdout": "",
            "stderr": f"沙箱调用超时（超过 {eff_timeout} 秒）",
            "output_files": [],
        }
    except Exception as exc:
        return {
            "ok": False,
            "exit_code": -1,
            "timed_out": False,
            "duration_ms": 0,
            "stdout": "",
            "stderr": f"沙箱服务不可用: {type(exc).__name__}: {exc}",
            "output_files": [],
        }
