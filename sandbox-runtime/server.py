"""agent-wokplat 独立代码执行沙箱服务（Sidecar, :8096）。

安全特性：
- 配合 Docker internal 网络、只读根文件系统、非 root、cap_drop ALL、tmpfs noexec；
- 每次执行创建随机隔离工作区 /tmp/run_<hex>/{in,work,out,mpl}，执行完立即销毁；
- 仅通过 HTTP 显式拷入 input_files、拷出 out/ 目录产物，严禁共享宿主机目录；
- 子进程使用独立进程组（start_new_session=True），超时 killpg 强杀整个进程组。
"""
from __future__ import annotations

import asyncio
import base64
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

PORT = int(os.environ.get("PORT", "8096"))
MAX_CONCURRENCY = max(1, int(os.environ.get("SANDBOX_MAX_CONCURRENCY", "4")))
MAX_TIMEOUT = max(5, min(300, int(os.environ.get("SANDBOX_MAX_TIMEOUT", "120"))))
MAX_CODE_BYTES = 256 * 1024          # 256 KB 代码上限
MAX_INPUT_FILE_BYTES = 15 * 1024 * 1024
MAX_INPUT_TOTAL_BYTES = 30 * 1024 * 1024
MAX_OUTPUT_FILES = 10
MAX_OUTPUT_FILE_BYTES = 20 * 1024 * 1024
MAX_OUTPUT_TOTAL_BYTES = 40 * 1024 * 1024
MAX_STREAM_BYTES = 200 * 1024        # stdout / stderr 单字段 200 KB 上限

_SAFE_NAME_RE = re.compile(r"^[^/\\\x00]{1,128}$")
_SEM = asyncio.Semaphore(MAX_CONCURRENCY)
_ACTIVE_RUNS = 0

app = FastAPI(title="agent-wokplat-code-sandbox", version="1.0.0")


class InputFile(BaseModel):
    name: str
    content_b64: str


class ExecuteRequest(BaseModel):
    code: str = Field(..., min_length=1)
    timeout: int = Field(default=30, ge=1, le=300)
    input_files: list[InputFile] = Field(default_factory=list)


def _validate_filename(name: str) -> str:
    clean = (name or "").strip()
    if not clean or clean in (".", "..") or not _SAFE_NAME_RE.match(clean):
        raise HTTPException(status_code=400, detail=f"非法文件名: {name}")
    return clean


def _truncate_text(data: bytes, limit: int = MAX_STREAM_BYTES) -> tuple[str, bool]:
    if len(data) <= limit:
        return data.decode("utf-8", errors="replace"), False
    head = data[:limit].decode("utf-8", errors="replace")
    return head + f"\n...[输出已截断，原始长度 {len(data)} 字节]", True


def _run_in_subprocess(code: str, timeout: int, input_files: list[tuple[str, bytes]]) -> dict[str, Any]:
    run_id = secrets.token_hex(16)
    run_dir = Path("/tmp") / f"run_{run_id}"
    in_dir = run_dir / "in"
    work_dir = run_dir / "work"
    out_dir = run_dir / "out"
    mpl_dir = run_dir / "mpl"
    script_path = run_dir / "_script.py"

    started = time.monotonic()
    try:
        for d in (in_dir, work_dir, out_dir, mpl_dir):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(run_dir, 0o700)

        for fname, raw in input_files:
            fp = in_dir / fname
            fp.write_bytes(raw)
            os.chmod(fp, 0o444)
        os.chmod(in_dir, 0o555)

        script_path.write_text(code, encoding="utf-8")
        os.chmod(script_path, 0o444)

        clean_env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(work_dir),
            "TMPDIR": str(work_dir),
            "PYTHONIOENCODING": "utf-8",
            "MPLBACKEND": "Agg",
            "MPLCONFIGDIR": str(mpl_dir),
            "SANDBOX_RUN_DIR": str(run_dir),
            "SANDBOX_IN_DIR": str(in_dir),
            "SANDBOX_WORK_DIR": str(work_dir),
            "SANDBOX_OUT_DIR": str(out_dir),
            "SANDBOX_CPU_LIMIT": str(timeout + 5),
            "SANDBOX_MAX_FILE_BYTES": str(MAX_OUTPUT_FILE_BYTES),
        }

        proc = subprocess.Popen(
            [sys.executable, "-I", "/app/audit_runner.py", str(script_path)],
            cwd=str(out_dir),
            env=clean_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )

        timed_out = False
        try:
            out_b, err_b = proc.communicate(timeout=timeout)
            exit_code = int(proc.returncode or 0)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                out_b, err_b = proc.communicate(timeout=3)
            except Exception:
                out_b, err_b = b"", b""
            exit_code = 124

        stdout_txt, trunc_out = _truncate_text(out_b or b"")
        stderr_txt, trunc_err = _truncate_text(err_b or b"")
        if timed_out:
            stderr_txt = (stderr_txt + f"\n[sandbox] 脚本执行超时（超过 {timeout} 秒），已强制终止。").strip()

        # 回收 out/ 下的普通文件（严禁跟随符号链接）
        output_files: list[dict[str, Any]] = []
        total_out = 0
        if out_dir.is_dir():
            for entry in sorted(out_dir.iterdir(), key=lambda p: p.name):
                if len(output_files) >= MAX_OUTPUT_FILES:
                    break
                if entry.is_symlink() or not entry.is_file():
                    continue
                if entry.name.startswith("."):
                    continue
                sz = entry.stat().st_size
                if sz <= 0 or sz > MAX_OUTPUT_FILE_BYTES:
                    continue
                if total_out + sz > MAX_OUTPUT_TOTAL_BYTES:
                    break
                raw = entry.read_bytes()
                total_out += len(raw)
                output_files.append({
                    "name": entry.name,
                    "size": len(raw),
                    "content_b64": base64.b64encode(raw).decode("ascii"),
                })

        return {
            "ok": (exit_code == 0 and not timed_out),
            "exit_code": exit_code,
            "timed_out": timed_out,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "stdout": stdout_txt,
            "stderr": stderr_txt,
            "output_files": output_files,
            "truncated_stdout": trunc_out or trunc_err,
        }
    finally:
        try:
            if in_dir.exists():
                os.chmod(in_dir, 0o700)
                for p in in_dir.iterdir():
                    try:
                        os.chmod(p, 0o600)
                    except Exception:
                        pass
            if script_path.exists():
                os.chmod(script_path, 0o600)
        except Exception:
            pass
        shutil.rmtree(run_dir, ignore_errors=True)


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "service": "code-sandbox",
        "python": sys.version.split()[0],
        "max_concurrency": MAX_CONCURRENCY,
        "active_runs": _ACTIVE_RUNS,
    }


@app.post("/execute")
async def execute(req: ExecuteRequest) -> dict[str, Any]:
    global _ACTIVE_RUNS
    if len(req.code.encode("utf-8")) > MAX_CODE_BYTES:
        raise HTTPException(status_code=400, detail="代码长度超过 256KB 上限")

    timeout = max(1, min(MAX_TIMEOUT, int(req.timeout)))
    decoded_inputs: list[tuple[str, bytes]] = []
    total_in = 0
    for item in req.input_files:
        fname = _validate_filename(item.name)
        try:
            raw = base64.b64decode(item.content_b64, validate=True)
        except Exception:
            raise HTTPException(status_code=400, detail=f"文件 {fname} 的 base64 编码无效")
        if len(raw) > MAX_INPUT_FILE_BYTES:
            raise HTTPException(status_code=400, detail=f"输入文件 {fname} 超过 15MB 上限")
        total_in += len(raw)
        if total_in > MAX_INPUT_TOTAL_BYTES:
            raise HTTPException(status_code=400, detail="输入文件总大小超过 30MB 上限")
        decoded_inputs.append((fname, raw))

    async with _SEM:
        _ACTIVE_RUNS += 1
        try:
            return await asyncio.to_thread(_run_in_subprocess, req.code, timeout, decoded_inputs)
        finally:
            _ACTIVE_RUNS -= 1
