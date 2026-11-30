"""阶段 3 端到端集成测试：验证多渠道安装（DSH_HOME / .tgz 上传 / 本地 MCP Bundle）、工具自动识别、打包下载、图标/详情与导出。

在 agent-wokplat-api 容器内运行。
"""
from __future__ import annotations

import io
import json
import shutil
import sys
import tarfile
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import get_session_factory
from app.models import MCPServer, Plugin
from app.services import mcp_service, plugin_runtime_client

BASE = "http://127.0.0.1:8000"
PLUGINS_ROOT = Path("/srv/data/artifacts/plugins")
EXPORTS_ROOT = Path("/srv/app/dsh-exports")


def main() -> None:
    tmp_mcp_bundle = Path("/srv/data/artifacts/plugins/.tmp_mcp_src_test")
    aqua_key = "dsh-client-ui-aqua"
    tgz_key = "_e2e_tgz_tool"
    mcp_bundle_key = "_e2e_mcp_bundle"
    mcp_srv_name = "_e2e_mcp_srv"

    try:
        with httpx.Client(base_url=BASE, timeout=30.0, trust_env=False) as c:
            # 1. GET /dsh/installed 扫描真实 DSH_HOME
            r = c.get("/dsh/installed")
            assert r.status_code == 200, r.text
            dsh_info = r.json()
            assert dsh_info["exists"] is True and len(dsh_info["bundles"]) >= 5, dsh_info
            pkg_names = {b["package_name"] for b in dsh_info["bundles"]}
            assert "@deepseek-ai/dsh-client-ui-aqua" in pkg_names, pkg_names
            print(f"CHECK 1 OK: /dsh/installed discovered {len(dsh_info['bundles'])} real DSH bundles")

            # 2. POST /plugins/install-dsh 导入真实 DSH UI 插件并校验分类为 ui-only
            c.delete(f"/plugins/{aqua_key}")
            r = c.post("/plugins/install-dsh", json={"target": "@deepseek-ai/dsh-client-ui-aqua", "overwrite": True})
            assert r.status_code == 200, r.text
            aqua = r.json()
            assert aqua["dsh_kind"] == "ui-only" and aqua["extension_point"] == "ClientUI", aqua
            assert (PLUGINS_ROOT / aqua_key / "package.json").is_file()
            assert (PLUGINS_ROOT / aqua_key / "lib" / "index.js").is_file()
            print("CHECK 2 OK: /plugins/install-dsh imported real @deepseek-ai/dsh-client-ui-aqua as ui-only")

            # 3. GET /plugins/pii_guard/bundle.tgz 下载打包 + POST /plugins/install-upload 回传自定义工具包
            r_tgz = c.get("/plugins/pii_guard/bundle.tgz")
            assert r_tgz.status_code == 200 and len(r_tgz.content) > 200, r_tgz.status_code
            with tarfile.open(fileobj=io.BytesIO(r_tgz.content), mode="r:gz") as tf:
                names = tf.getnames()
                assert "package/package.json" in names and "package/index.js" in names, names

            # 构造一个含真实 ctx.tools.register('tgz_echo') 的 .tgz 插件包上传安装
            c.delete(f"/plugins/{tgz_key}")
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                files = {
                    "package/package.json": json.dumps({
                        "name": f"@test/{tgz_key}",
                        "version": "1.2.0",
                        "type": "module",
                        "description": "TGZ upload DSH Host tool test",
                        "exports": {".": "./index.js"},
                        "dsh": {"bundle": {"patch": "./cordis.patch.yml"}},
                    }),
                    "package/cordis.patch.yml": f"- insert:\n    - id: {tgz_key}\n      name: '@test/{tgz_key}'\n      config: {{ prefix: 'TGZ-OK' }}\n",
                    "package/index.js": (
                        "export const inject = ['tools'];\n"
                        "export function apply(ctx, config) {\n"
                        "  ctx.effect(() => ctx.tools.register({\n"
                        "    name: 'tgz_echo',\n"
                        "    description: 'Echo from tgz bundle',\n"
                        "    parameters: { type: 'object', properties: { msg: { type: 'string' } } },\n"
                        "    async execute(args) { return `${config.prefix || 'OK'}:${args.msg || ''}`; },\n"
                        "  }));\n"
                        "}\n"
                    ),
                }
                for arc, txt in files.items():
                    raw = txt.encode("utf-8")
                    ti = tarfile.TarInfo(arc)
                    ti.size = len(raw)
                    tf.addfile(ti, io.BytesIO(raw))

            r_up = c.post(
                "/plugins/install-upload",
                files={"file": (f"{tgz_key}.tgz", buf.getvalue(), "application/gzip")},
                data={"overwrite": "true"},
            )
            assert r_up.status_code == 200, r_up.text
            up = r_up.json()
            assert up["dsh_kind"] == "host" and up["extension_point"] == "ToolProvider", up
            assert "tgz_echo" in up["dsh_tools"], up
            exec_res = plugin_runtime_client.execute_tool(
                "_e2e_tgz_scope", [{"key": tgz_key, "config": {}}], "tgz_echo", {"msg": "works"}
            )
            assert exec_res["ok"] and exec_res["result"] == "TGZ-OK:works", exec_res
            print("CHECK 3 OK: bundle.tgz pack + /plugins/install-upload + live ToolProvider execution verified")

            # 4. DSH MCP Bundle 双向导通：导出 amap MCP + 本地导入测试 MCP Bundle 自动注册 MCPServer
            r_mexp = c.post("/dsh/export/mcp/amap-maps-streamableHTTP")
            assert r_mexp.status_code == 200, r_mexp.text
            mexp = r_mexp.json()
            assert Path(mexp["path"], "cordis.patch.yml").is_file()

            if tmp_mcp_bundle.exists():
                shutil.rmtree(tmp_mcp_bundle)
            tmp_mcp_bundle.mkdir(parents=True, exist_ok=True)
            (tmp_mcp_bundle / "package.json").write_text(json.dumps({
                "name": f"@local/{mcp_bundle_key}",
                "version": "1.0.0",
                "type": "module",
                "description": "E2E MCP bundle",
                "dsh": {"bundle": {"patch": "./cordis.patch.yml"}},
            }), encoding="utf-8")
            (tmp_mcp_bundle / "cordis.patch.yml").write_text(
                f"- insert:\n"
                f"    - id: {mcp_srv_name}\n"
                f"      name: '@deepseek-ai/dsh-mcp-client'\n"
                f"      config:\n"
                f"        serverName: '{mcp_srv_name}'\n"
                f"        transport: 'streamable-http'\n"
                f"        url: 'http://127.0.0.1:19999/mcp'\n",
                encoding="utf-8",
            )
            r_mloc = c.post("/plugins/install-local", json={"directory": str(tmp_mcp_bundle), "overwrite": True})
            assert r_mloc.status_code == 200, r_mloc.text
            mloc = r_mloc.json()
            assert mloc["dsh_kind"] == "mcp-bundle" and mcp_srv_name in mloc["mcp_servers"], mloc
            db = get_session_factory()()
            try:
                srv = db.query(MCPServer).filter(MCPServer.name == mcp_srv_name).first()
                assert srv is not None and srv.transport == "http" and srv.endpoint == "http://127.0.0.1:19999/mcp"
            finally:
                db.close()
            assert Path(f"/srv/data/artifacts/mcp/{mcp_srv_name}/mcp.json").is_file()
            print("CHECK 4 OK: DSH MCP Bundle bidirectional export & auto-registration into MCPServer verified")

            # 5. GET /plugins/pii_guard/icon & /detail
            r_ic = c.get("/plugins/pii_guard/icon")
            assert r_ic.status_code == 200 and "<svg" in r_ic.text
            r_dt = c.get("/plugins/pii_guard/detail")
            assert r_dt.status_code == 200 and r_dt.json()["index_js"] and r_dt.json()["patch_yml"]
            print("CHECK 5 OK: /icon and /detail endpoints verified")

            # Clean uninstall via API
            for k in (aqua_key, tgz_key, mcp_bundle_key):
                c.delete(f"/plugins/{k}")
        print("ALL PHASE 3 E2E CHECKS PASSED!")
    finally:
        for p in (tmp_mcp_bundle, Path("/srv/data/artifacts/plugin-storage/_e2e_tgz_scope"), EXPORTS_ROOT / "mcp" / "amap-maps-streamableHTTP"):
            if p.exists():
                shutil.rmtree(p, ignore_errors=True)
        db = get_session_factory()()
        try:
            for k in (aqua_key, tgz_key, mcp_bundle_key):
                db.query(Plugin).filter(Plugin.key == k).delete()
            db.query(MCPServer).filter(MCPServer.name == mcp_srv_name).delete()
            db.commit()
        finally:
            db.close()
        shutil.rmtree(Path(f"/srv/data/artifacts/mcp/{mcp_srv_name}"), ignore_errors=True)
        plugin_runtime_client.reload()


if __name__ == "__main__":
    main()
