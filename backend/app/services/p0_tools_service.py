"""P0 核心通用工具实现：
1. get_current_time：精确时间、星期、本月/本周范围与工作日推算
2. file_list / file_read / file_write：受限会话级产物目录（outputs/）文件读写与多格式解析
3. web_fetch：带严格 SSRF 防护（含重定向逐跳校验）的网页正文抓取与 Markdown 清洗
4. web_search：优先走 DSH 联网插件，无插件时自动兜底（支持 Tavily / SearXNG / DuckDuckGo HTML）
"""
from __future__ import annotations

import calendar
import html
import ipaddress
import os
import re
import secrets
import socket
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx

from . import chunking_service
from .artifact_files import list_run_files, outputs_root, run_output_dir
from .audit_service import audit

_CN_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
_EN_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

_ALLOWED_WRITE_EXTS = {
    ".txt", ".md", ".markdown", ".json", ".csv", ".tsv",
    ".html", ".htm", ".xml", ".yaml", ".yml", ".sql", ".py", ".log",
}
_SAFE_FILENAME_RE = re.compile(r"^[^/\\\x00]{1,128}$")
_MAX_READ_FILE_BYTES = 20 * 1024 * 1024
_MAX_WRITE_BYTES = 5 * 1024 * 1024

_BLOCKED_HOSTNAMES = {
    "localhost", "localhost.localdomain", "host.docker.internal",
    "mysql", "qdrant", "neo4j", "api", "code-sandbox",
    "model-service", "plugin-runtime", "metadata.google.internal",
}


# ── 1. get_current_time ───────────────────────────────────────────────────────

def _get_tz(tz_name: str):
    clean = (tz_name or "Asia/Shanghai").strip()
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(clean), clean
    except Exception:
        if clean in ("UTC", "Etc/UTC", "GMT"):
            return timezone.utc, "UTC"
        # slim 镜像若未装 tzdata，对默认北京时间回退固定 UTC+8
        return timezone(timedelta(hours=8)), "Asia/Shanghai (UTC+8)"


def _shift_workdays(d: date, delta: int) -> date:
    if delta == 0:
        return d
    step = 1 if delta > 0 else -1
    rem = abs(delta)
    cur = d
    while rem > 0:
        cur += timedelta(days=step)
        if cur.weekday() < 5:
            rem -= 1
    return cur


def get_current_time(
    tz_name: str = "Asia/Shanghai",
    offset_days: int = 0,
    offset_workdays: int = 0,
) -> str:
    tz, label = _get_tz(tz_name)
    now = datetime.now(tz)
    today = now.date()
    wd = today.weekday()

    week_start = today - timedelta(days=wd)
    week_end = week_start + timedelta(days=6)
    last_day = calendar.monthrange(today.year, today.month)[1]
    month_start = today.replace(day=1)
    month_end = today.replace(day=last_day)
    prev_workday = _shift_workdays(today, -1)
    next_workday = _shift_workdays(today, 1)

    lines = [
        f"时区: {label}",
        f"当前时间: {now.strftime('%Y-%m-%d %H:%M:%S')} ({now.isoformat(timespec='seconds')})",
        f"当前日期: {today.isoformat()}（紧凑格式: {today.strftime('%Y%m%d')}，{_CN_WEEKDAYS[wd]} / {_EN_WEEKDAYS[wd]}，第 {today.isocalendar().week} 周）",
        f"本周范围: {week_start.isoformat()} ~ {week_end.isoformat()}",
        f"本月范围: {month_start.isoformat()} ~ {month_end.isoformat()}",
        f"上一工作日: {prev_workday.isoformat()}（{prev_workday.strftime('%Y%m%d')}） | 下一工作日: {next_workday.isoformat()}（{next_workday.strftime('%Y%m%d')}）",
    ]

    if offset_days:
        target = today + timedelta(days=int(offset_days))
        lines.append(
            f"自然日偏移({int(offset_days):+d}天): {target.isoformat()}（紧凑格式: {target.strftime('%Y%m%d')}，{_CN_WEEKDAYS[target.weekday()]}）"
        )
    if offset_workdays:
        target_w = _shift_workdays(today, int(offset_workdays))
        lines.append(
            f"工作日偏移({int(offset_workdays):+d}工作日): {target_w.isoformat()}（紧凑格式: {target_w.strftime('%Y%m%d')}，{_CN_WEEKDAYS[target_w.weekday()]}）"
        )
    return "\n".join(lines)


# ── 2. file_list / file_read / file_write ─────────────────────────────────────

def _resolve_output_file(path_ref: str, last_run_key: str = "") -> Path | None:
    clean = str(path_ref or "").strip().replace("\\", "/").lstrip("/")
    if not clean or ".." in clean.split("/"):
        return None
    if clean.startswith("files/"):
        clean = clean[len("files/"):]
    root = outputs_root().resolve()

    if "/" in clean:
        parts = [p for p in clean.split("/") if p]
        if len(parts) != 2:
            return None
        cand = (root / parts[0] / parts[1]).resolve()
        if str(cand).startswith(str(root) + os.sep) and cand.is_file() and not cand.is_symlink():
            return cand
        return None

    # 单文件名：优先查当前/最近 run_key，再按修改时间倒序扫描 outputs/ 下最近匹配文件
    if last_run_key:
        cand = (run_output_dir(last_run_key) / clean).resolve()
        if str(cand).startswith(str(root) + os.sep) and cand.is_file() and not cand.is_symlink():
            return cand

    if root.is_dir():
        dirs = sorted(
            (d for d in root.iterdir() if d.is_dir() and not d.name.startswith(".")),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for d in dirs[:50]:
            cand = (d / clean).resolve()
            if str(cand).startswith(str(root) + os.sep) and cand.is_file() and not cand.is_symlink():
                return cand
    return None


def file_list(run_key: str = "", limit: int = 30, last_run_key: str = "") -> str:
    root = outputs_root().resolve()
    lim = max(1, min(100, int(limit or 30)))

    if run_key:
        clean_rk = run_key.strip().replace("\\", "/")
        if ".." in clean_rk or "/" in clean_rk:
            return f"非法 run_key: {run_key}"
        files = list_run_files(clean_rk)
        if not files:
            return f"目录 outputs/{clean_rk} 下暂无文件。"
        lines = [f"【outputs/{clean_rk} 文件列表（共 {len(files)} 个）】"]
        for f in files[:lim]:
            lines.append(f"- {clean_rk}/{f['name']} ({f['size']} bytes) | 下载: {f['download_url']}")
        return "\n".join(lines)

    if not root.is_dir():
        return "当前产物目录暂无任何文件。"

    entries: list[tuple[float, str, int, str]] = []
    for d in root.iterdir():
        if not d.is_dir() or d.name.startswith("."):
            continue
        for f in d.iterdir():
            if f.is_symlink() or not f.is_file() or f.name.startswith("."):
                continue
            st = f.stat()
            priority = 1e18 if (last_run_key and d.name == last_run_key) else st.st_mtime
            entries.append((priority, f"{d.name}/{f.name}", st.st_size, f"/files/{d.name}/{f.name}"))

    if not entries:
        return "当前产物目录暂无任何文件。"

    entries.sort(key=lambda x: x[0], reverse=True)
    lines = [f"【可访问产物文件（显示最近 {min(len(entries), lim)} / 共 {len(entries)} 个）】"]
    for _, rel, sz, url in entries[:lim]:
        lines.append(f"- {rel} ({sz} bytes) | 下载: {url}")
    return "\n".join(lines)


def file_read(path: str, offset: int = 0, max_chars: int = 12000, last_run_key: str = "") -> str:
    target = _resolve_output_file(path, last_run_key=last_run_key)
    if target is None:
        return f"文件不存在或无权访问: {path}（仅允许读取 outputs/ 下的产物文件，可先调用 file_list 查看）"

    sz = target.stat().st_size
    if sz > _MAX_READ_FILE_BYTES:
        return f"文件过大（{sz} bytes），超过单次读取上限（20MB）。请使用 code_execute 分块处理。"

    raw = target.read_bytes()
    text, ext = chunking_service.parse_file(target.name, raw)

    off = max(0, int(offset or 0))
    lim = max(500, min(40000, int(max_chars or 12000)))
    total_len = len(text)
    chunk = text[off: off + lim]
    rel = f"{target.parent.name}/{target.name}"

    header = f"[file_read] {rel} (type={ext}, size={sz}B, chars={off}..{off + len(chunk)}/{total_len})"
    if off + len(chunk) < total_len:
        footer = f"\n...[剩余 {total_len - (off + len(chunk))} 字符，可传 offset={off + len(chunk)} 继续读取]"
    else:
        footer = ""
    return f"{header}\n{chunk}{footer}"


def file_write(
    db,
    agent,
    filename: str,
    content: str,
    run_key: str = "",
    append: bool = False,
    set_last_run_key_cb=None,
) -> str:
    clean_name = (filename or "").strip()
    if not clean_name or clean_name in (".", "..") or clean_name.startswith(".") or not _SAFE_FILENAME_RE.match(clean_name):
        return f"非法文件名: {filename}（仅支持单段文件名，不能含路径分隔符或以点开头）"

    ext = ("." + clean_name.rsplit(".", 1)[-1].lower()) if "." in clean_name else ".txt"
    if ext not in _ALLOWED_WRITE_EXTS:
        return (
            f"file_write 仅支持文本/结构化文件（{', '.join(sorted(_ALLOWED_WRITE_EXTS))}）。"
            f"如需生成 {ext} 二进制文档（如 .docx/.xlsx/.pdf/.png），请使用 code_execute 工具。"
        )

    data = (content or "").encode("utf-8")
    if len(data) > _MAX_WRITE_BYTES:
        return f"写入内容过大（{len(data)} bytes），超过 5MB 上限。"

    rk = (run_key or "").strip()
    if rk and (".." in rk or "/" in rk or "\\" in rk):
        return f"非法 run_key: {run_key}"
    if not rk:
        rk = f"file-{int(time.time() * 1000)}-{secrets.token_hex(2)}"
    if set_last_run_key_cb:
        set_last_run_key_cb(rk)

    out_dir = run_output_dir(rk)
    target = (out_dir / clean_name).resolve()
    if not str(target).startswith(str(out_dir.resolve()) + os.sep):
        return f"目标路径越界: {filename}"

    if append and target.is_file():
        with target.open("ab") as f:
            f.write(data)
    else:
        target.write_bytes(data)

    final_size = target.stat().st_size
    if db is not None:
        try:
            actor = getattr(agent, "name", None) or "orchestrator"
            audit(
                db,
                actor=str(actor),
                action="file_write",
                resource=f"{rk}/{clean_name}",
                detail={"size": final_size, "append": bool(append)},
            )
            db.commit()
        except Exception:
            pass

    url = f"/files/{rk}/{clean_name}"
    return (
        f"[file_write] 已写入 outputs/{rk}/{clean_name}（{final_size} bytes）\n"
        f"[交付文件] {clean_name}|{url}|{final_size}"
    )


# ── 3. web_fetch（严格 SSRF 防护 + HTML 转干净文本）────────────────────────────

def _is_ip_public(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False
    return True


def _validate_public_url(url: str) -> tuple[bool, str]:
    raw = (url or "").strip()
    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return False, "URL 解析失败"
    if parsed.scheme not in ("http", "https"):
        return False, f"仅支持 http/https 协议，拒绝: {parsed.scheme or '(空)'}"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "URL 缺少主机名"
    if host in _BLOCKED_HOSTNAMES or host.endswith((".local", ".internal", ".localhost")):
        return False, f"[SSRF 拦截] 禁止访问内网或受保护主机: {host}"

    # 若主机名本身是 IP，直接校验
    try:
        ipaddress.ip_address(host)
        if not _is_ip_public(host):
            return False, f"[SSRF 拦截] 禁止访问私有/回环/保留 IP: {host}"
        return True, ""
    except ValueError:
        pass

    # 解析 DNS，确保所有解析出的 IP 均为公网 IP
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except Exception as exc:
        return False, f"域名解析失败 ({host}): {exc}"
    if not infos:
        return False, f"域名未解析到有效 IP: {host}"
    for info in infos:
        ip = info[4][0]
        if not _is_ip_public(ip):
            return False, f"[SSRF 拦截] 域名 {host} 解析到非公网地址 ({ip})，已拒绝访问"
    return True, ""


class _CleanHTMLParser(HTMLParser):
    _SKIP_TAGS = {"script", "style", "noscript", "svg", "iframe", "template", "head"}
    _BLOCK_TAGS = {"p", "div", "section", "article", "br", "tr", "hr", "blockquote", "pre"}
    _HEADING_TAGS = {"h1": "# ", "h2": "## ", "h3": "### ", "h4": "#### "}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = True
            return
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t in self._HEADING_TAGS:
            self._parts.append("\n\n" + self._HEADING_TAGS[t])
        elif t == "li":
            self._parts.append("\n- ")
        elif t in ("td", "th"):
            self._parts.append(" | ")
        elif t in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
            return
        if t in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t in self._HEADING_TAGS or t in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
            return
        if self._skip_depth > 0:
            return
        txt = re.sub(r"[ \t\r\f\v]+", " ", data)
        if txt.strip():
            self._parts.append(txt)

    def get_markdown(self) -> tuple[str, str]:
        raw = "".join(self._parts)
        raw = re.sub(r"\n{3,}", "\n\n", raw).strip()
        return self.title.strip(), raw


def _html_to_text(html_str: str) -> tuple[str, str]:
    parser = _CleanHTMLParser()
    parser.feed(html_str)
    parser.close()
    return parser.get_markdown()


def web_fetch(url: str, max_chars: int = 12000, timeout: int = 15) -> str:
    cur_url = (url or "").strip()
    eff_timeout = max(3, min(30, int(timeout or 15)))
    lim = max(500, min(30000, int(max_chars or 12000)))
    max_bytes = 2 * 1024 * 1024

    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; AgentWokplatBot/1.0)",
        "Accept": "text/html,application/xhtml+xml,application/json,text/plain;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }

    try:
        with httpx.Client(timeout=eff_timeout, follow_redirects=False, trust_env=False) as client:
            resp = None
            for _ in range(6):
                ok, reason = _validate_public_url(cur_url)
                if not ok:
                    return f"web_fetch 被拒绝: {reason}"
                resp = client.get(cur_url, headers=headers)
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                    if not loc:
                        break
                    cur_url = urllib.parse.urljoin(cur_url, loc)
                    continue
                break
            if resp is None:
                return "web_fetch 失败: 未收到响应"
            if resp.status_code >= 400:
                return f"web_fetch 请求失败: HTTP {resp.status_code} ({cur_url})"

            raw = resp.content[:max_bytes]
            ctype = (resp.headers.get("content-type") or "").lower()
            enc = resp.encoding or "utf-8"
            try:
                body_text = raw.decode(enc, errors="replace")
            except LookupError:
                body_text = raw.decode("utf-8", errors="replace")

            title = ""
            if "html" in ctype or "<html" in body_text[:500].lower():
                title, clean = _html_to_text(body_text)
            else:
                clean = body_text.strip()

            total = len(clean)
            shown = clean[:lim]
            head = [f"[web_fetch] URL: {cur_url} (HTTP {resp.status_code}, chars={len(shown)}/{total})"]
            if title:
                head.append(f"标题: {title}")
            tail = f"\n...[正文已截断，总长 {total} 字符]" if total > lim else ""
            return "\n".join(head) + "\n\n" + (shown or "(页面无可读正文)") + tail
    except httpx.TimeoutException:
        return f"web_fetch 超时（超过 {eff_timeout} 秒）: {cur_url}"
    except Exception as exc:
        return f"web_fetch 执行失败: {type(exc).__name__}: {exc}"


# ── 4. 内置 web_search 兜底（DSH 优先 → Tavily / SearXNG → DuckDuckGo HTML）───

def _ddg_html_search(query: str, max_results: int = 8) -> list[dict[str, str]]:
    r = httpx.post(
        "https://html.duckduckgo.com/html/",
        data={"q": query},
        headers={"User-Agent": "Mozilla/5.0 (compatible; AgentWokplatBot/1.0)"},
        timeout=12.0,
        follow_redirects=True,
    )
    r.raise_for_status()
    page = r.text
    results: list[dict[str, str]] = []
    # 解析 DDG HTML 结果块
    link_pat = re.compile(
        r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        re.S | re.I,
    )
    snip_pat = re.compile(
        r'<a[^>]*class="result__snippet"[^>]*>(.*?)</a>|<div[^>]*class="result__snippet"[^>]*>(.*?)</div>',
        re.S | re.I,
    )
    links = link_pat.findall(page)
    snips = snip_pat.findall(page)
    for idx, (href, raw_title) in enumerate(links[:max_results]):
        title = html.unescape(re.sub(r"<[^>]+>", "", raw_title)).strip()
        snip_raw = (snips[idx][0] or snips[idx][1]) if idx < len(snips) else ""
        snippet = html.unescape(re.sub(r"<[^>]+>", "", snip_raw)).strip()
        # 还原 DDG uddg 跳转链接
        parsed = urllib.parse.urlparse(href)
        qs = urllib.parse.parse_qs(parsed.query)
        real_url = qs.get("uddg", [href])[0]
        if title or real_url:
            results.append({"title": title, "url": real_url, "snippet": snippet})
    return results


def web_search(query: str, max_results: int = 8) -> str:
    q = (query or "").strip()
    if not q:
        return "搜索关键词不能为空。"
    lim = max(1, min(15, int(max_results or 8)))

    # 1) 优先走 DSH 联网搜索插件（若已安装并可用）
    try:
        from . import plugin_runtime_client

        caps = plugin_runtime_client.get_global_capabilities()
        if caps.get("web_search_providers"):
            r = plugin_runtime_client.web_search(query=q, max_results=lim)
            lines = []
            if r.get("content"):
                lines.append(str(r["content"]))
            for idx, src in enumerate(r.get("sources") or [], 1):
                lines.append(f"[{idx}] {src.get('title', '')} ({src.get('url', '')})\n{src.get('snippet', '')}")
            if lines:
                return "\n\n".join(lines)
    except Exception:
        pass

    # 2) 可选 Tavily API（环境变量 AWS_TAVILY_API_KEY）
    tavily_key = (os.environ.get("AWS_TAVILY_API_KEY") or os.environ.get("TAVILY_API_KEY") or "").strip()
    if tavily_key:
        try:
            r = httpx.post(
                "https://api.tavily.com/search",
                json={"api_key": tavily_key, "query": q, "max_results": lim},
                timeout=12.0,
            )
            r.raise_for_status()
            data = r.json()
            lines = []
            for idx, item in enumerate(data.get("results") or [], 1):
                lines.append(f"[{idx}] {item.get('title', '')} ({item.get('url', '')})\n{item.get('content', '')[:400]}")
            if lines:
                return "\n\n".join(lines)
        except Exception:
            pass

    # 3) 可选私有 SearXNG（环境变量 AWS_SEARXNG_URL）
    searx_url = (os.environ.get("AWS_SEARXNG_URL") or "").strip().rstrip("/")
    if searx_url:
        try:
            r = httpx.get(
                f"{searx_url}/search",
                params={"q": q, "format": "json"},
                timeout=12.0,
            )
            r.raise_for_status()
            data = r.json()
            lines = []
            for idx, item in enumerate((data.get("results") or [])[:lim], 1):
                lines.append(f"[{idx}] {item.get('title', '')} ({item.get('url', '')})\n{item.get('content', '')[:400]}")
            if lines:
                return "\n\n".join(lines)
        except Exception:
            pass

    # 4) 免费兜底：DuckDuckGo HTML
    try:
        items = _ddg_html_search(q, max_results=lim)
        if items:
            return "\n\n".join(
                f"[{i}] {it['title']} ({it['url']})\n{it['snippet']}"
                for i, it in enumerate(items, 1)
            )
        return "未搜索到相关内容。"
    except Exception as exc:
        return f"web_search 当前不可用（离线或搜索源受限）: {type(exc).__name__}: {exc}"
