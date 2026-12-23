"""沙箱子进程隔离执行入口（CPython 内核级 sys.addaudithook + resource 限额）。

此脚本由 server.py 以 `python3 -I /app/audit_runner.py <script_path>` 启动：
1. 应用 POSIX resource 限额（CPU 时间、单文件写入大小）；
2. 配置 matplotlib 非交互后端与中文字体回退；
3. 安装不可卸载的 CPython sys.addaudithook，拦截高危系统调用、网络、进程创建、跨目录访问；
4. 在干净的命名空间中执行用户脚本。
"""
from __future__ import annotations

import os
import resource
import sys
import traceback
from pathlib import Path


def _apply_limits() -> None:
    try:
        cpu_limit = max(5, int(os.environ.get("SANDBOX_CPU_LIMIT", "35")))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit + 5))
    except Exception:
        pass
    try:
        max_fsize = max(1024 * 1024, int(os.environ.get("SANDBOX_MAX_FILE_BYTES", str(32 * 1024 * 1024))))
        resource.setrlimit(resource.RLIMIT_FSIZE, (max_fsize, max_fsize))
    except Exception:
        pass


def _configure_matplotlib() -> None:
    os.environ.setdefault("MPLBACKEND", "Agg")
    try:
        import matplotlib
        matplotlib.use("Agg", force=True)
        import matplotlib.pyplot as plt
        plt.rcParams["font.sans-serif"] = ["WenQuanYi Zen Hei", "DejaVu Sans", "sans-serif"]
        plt.rcParams["axes.unicode_minus"] = False
    except Exception:
        pass


def _install_audit_hook(run_dir: Path, work_dir: Path, out_dir: Path, mpl_dir: Path) -> None:
    run_dir_str = str(run_dir.resolve())
    writable_roots = (
        str(work_dir.resolve()),
        str(out_dir.resolve()),
        str(mpl_dir.resolve()),
    )

    blocked_exact_events = {
        "subprocess.Popen",
        "os.system",
        "os.posix_spawn",
        "os.exec",
        "os.fork",
        "os.forkpty",
        "os.kill",
        "os.killpg",
        "socket.connect",
        "socket.bind",
        "socket.sendto",
        "socket.sendmsg",
        "socket.getaddrinfo",
        "ctypes.dlopen",
        "ctypes.dlsym",
        "ctypes.call_function",
        "webbrowser.open",
    }

    forbidden_read_prefixes = (
        "/proc",
        "/sys",
        "/etc/shadow",
        "/etc/gshadow",
        "/app",
    )

    write_only_events = {
        "os.remove",
        "os.unlink",
        "os.rmdir",
        "os.mkdir",
        "os.chmod",
        "os.chown",
        "os.truncate",
        "os.symlink",
        "os.link",
        "shutil.rmtree",
    }

    rename_events = {
        "os.rename",
        "os.replace",
    }

    def _resolve_path(raw) -> str | None:
        if raw is None or isinstance(raw, int):
            return None
        try:
            p = os.fsdecode(raw)
        except Exception:
            return None
        if not p:
            return None
        if not os.path.isabs(p):
            p = os.path.join(os.getcwd(), p)
        return os.path.realpath(p)

    def _is_under(path_str: str, prefix: str) -> bool:
        return path_str == prefix or path_str.startswith(prefix + os.sep)

    def _check_read_allowed(path_str: str, event: str) -> None:
        for pref in forbidden_read_prefixes:
            if _is_under(path_str, pref):
                raise PermissionError(f"[sandbox] 禁止访问受保护路径 ({event}): {path_str}")
        # 禁止跨任务读取 /tmp/run_* 兄弟目录
        if path_str.startswith("/tmp/run_") and not _is_under(path_str, run_dir_str):
            raise PermissionError(f"[sandbox] 禁止访问其他任务的临时目录 ({event})")

    def _check_write_allowed(path_str: str, event: str) -> None:
        _check_read_allowed(path_str, event)
        if not any(_is_under(path_str, root) for root in writable_roots):
            raise PermissionError(f"[sandbox] 写操作仅允许在 SANDBOX_WORK_DIR 或 SANDBOX_OUT_DIR 内 ({event}): {path_str}")

    def _audit_hook(event: str, args: tuple) -> None:
        if event in blocked_exact_events:
            raise PermissionError(f"[sandbox] 安全策略禁止操作: {event}")

        if event == "open":
            path_str = _resolve_path(args[0] if len(args) > 0 else None)
            if not path_str:
                return
            mode = str(args[1]) if len(args) > 1 and args[1] is not None else "r"
            flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
            is_write = any(ch in mode for ch in ("w", "a", "x", "+")) or bool(
                flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
            )
            if is_write:
                _check_write_allowed(path_str, event)
            else:
                _check_read_allowed(path_str, event)
            return

        if event in ("os.listdir", "os.scandir"):
            path_str = _resolve_path(args[0] if len(args) > 0 else ".")
            if path_str:
                _check_read_allowed(path_str, event)
                if path_str == "/tmp":
                    raise PermissionError("[sandbox] 禁止枚举 /tmp 根目录")
            return

        if event in write_only_events:
            path_str = _resolve_path(args[0] if len(args) > 0 else None)
            if path_str:
                _check_write_allowed(path_str, event)
            return

        if event in rename_events:
            src = _resolve_path(args[0] if len(args) > 0 else None)
            dst = _resolve_path(args[1] if len(args) > 1 else None)
            if src:
                _check_write_allowed(src, event)
            if dst:
                _check_write_allowed(dst, event)
            return

    sys.addaudithook(_audit_hook)


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: audit_runner.py <script_path>", file=sys.stderr)
        return 2

    script_path = Path(sys.argv[1]).resolve()
    run_dir = Path(os.environ["SANDBOX_RUN_DIR"]).resolve()
    work_dir = Path(os.environ["SANDBOX_WORK_DIR"]).resolve()
    out_dir = Path(os.environ["SANDBOX_OUT_DIR"]).resolve()
    mpl_dir = Path(os.environ["MPLCONFIGDIR"]).resolve()

    code_text = script_path.read_text(encoding="utf-8")
    # 兼容大模型常见的 ChatGPT Code Interpreter 肌肉记忆路径（/mnt/data），
    # 透明映射到本次任务的隔离输出目录，既一次成功又不降低隔离级别。
    out_str = str(out_dir)
    if "/mnt/data" in code_text:
        code_text = code_text.replace("/mnt/data/", out_str + "/").replace("/mnt/data", out_str)

    _apply_limits()
    _configure_matplotlib()
    _install_audit_hook(run_dir, work_dir, out_dir, mpl_dir)

    # 切到隔离输出目录（直接写相对路径即可自动交付）并清理 sys.path，防止导入 /app 下的沙箱服务代码
    os.chdir(str(out_dir))
    sys.path = [p for p in sys.path if not p.startswith("/app")]
    sys.path.insert(0, str(work_dir))

    user_globals = {
        "__name__": "__main__",
        "__file__": str(script_path),
        "__package__": None,
        "__builtins__": __builtins__,
    }

    try:
        compiled = compile(code_text, "<sandbox_script>", "exec")
        exec(compiled, user_globals, user_globals)
        return 0
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(str(exc.code), file=sys.stderr)
        return 1
    except Exception:
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
