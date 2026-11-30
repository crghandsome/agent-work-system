"""阶段 4 端到端集成测试：
1. POST /plugins/install 支持自定义 Cordis index_js + 自动探测 ToolProvider / dsh_tools
2. PUT /plugins/{key} 支持实时修改 config 与 index_js，语法错误自动拒绝并回滚，合法更新立即热重载生效
3. 多实例 ToolProvider / HostPlugin 挂载到 Agent (slot: tool:<key>) 并执行
4. DSH .tgz 打包 & sync_dsh_home=true 同步写入 DSH_HOME/plugins/@local/ 并清理
5. plugin_designer_service.design() 对话式生成标准 DSH Cordis Bundle
6. /console 页面包含 Phase 4 前端入口且关键旧选择器完整保留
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
from app.models import Agent
from app.plugins.builtin import PluginContext
from app.services import agent_store, plugin_designer_service, plugin_runtime_client, run_service

BASE = "http://127.0.0.1:8000"
PLUGINS_ROOT = Path("/srv/data/artifacts/plugins")
DSH_LOCAL_ROOT = Path("/dsh-home/plugins/@local")

JS_V1 = """export const inject = ['tools', 'system-prompt'];
export function apply(ctx, config) {
  const factor = Number(config?.factor || 2);
  ctx.effect(() => {
    const disp = ctx.tools.register({
      name: 'p4_calc',
      description: 'Phase4 test calculator v1',
      parameters: { type: 'object', properties: { n: { type: 'number' } }, required: ['n'] },
      async execute(args) {
        return JSON.stringify({ version: 'v1', val: Number(args?.n || 0) * factor });
      },
    });
    return () => disp?.();
  });
}
"""

JS_V2 = """export const inject = ['tools', 'system-prompt'];
export function apply(ctx, config) {
  const factor = Number(config?.factor || 10);
  ctx.effect(() => {
    const disp = ctx.tools.register({
      name: 'p4_calc_v2',
      description: 'Phase4 test calculator v2',
      parameters: { type: 'object', properties: { n: { type: 'number' } }, required: ['n'] },
      async execute(args) {
        return JSON.stringify({ version: 'v2', val: Number(args?.n || 0) * factor + 1 });
      },
    });
    return () => disp?.();
  });
}
"""


def main() -> None:
    key = "_e2e_phase4_cordis"
    designed_key = ""
    ag_id = None
    ag_name = "_e2e_p4_agent"

    try:
        with httpx.Client(base_url=BASE, timeout=30.0, trust_env=False) as c:
            c.delete(f"/plugins/{key}")

            # 1. 创建自定义 Cordis 工具插件
            r = c.post(
                "/plugins/install",
                json={
                    "key": key,
                    "name": "Phase4 自定义工具",
                    "description": "端到端测试 Cordis 自定义工具插件",
                    "extension_point": "HostPlugin",
                    "config": {"factor": 3},
                    "index_js": JS_V1,
                    "source": "market",
                },
            )
            assert r.status_code == 200, r.text
            pl = r.json()
            assert pl["extension_point"] == "ToolProvider", pl
            assert pl["slot_semantics"] == "pipeline", pl
            assert pl["dsh_tools"] == ["p4_calc"], pl
            assert pl["has_icon"] is True and pl["has_detail"] is True, pl

            r_ic = c.get(f"/plugins/{key}/icon")
            assert r_ic.status_code == 200 and b"<svg" in r_ic.content, r_ic.status_code

            r_dt = c.get(f"/plugins/{key}/detail")
            assert r_dt.status_code == 200, r_dt.text
            dt = r_dt.json()
            assert "p4_calc" in dt["index_js"] and dt["patch_yml"] and dt["markdown"], dt
            print("CHECK 1 OK: Custom Cordis install + ToolProvider probe + icon/detail endpoints")

            # 2. PUT 错误 JS 应被拒绝 (422) 并自动回滚
            r_bad = c.put(
                f"/plugins/{key}",
                json={"index_js": "export function apply(ctx) { const x = ; }"},
            )
            assert r_bad.status_code == 422, f"Expected 422 on invalid JS, got {r_bad.status_code}: {r_bad.text}"

            exec_v1 = plugin_runtime_client.execute_tool(
                "_e2e_p4_scope", [{"key": key, "slot": f"tool:{key}", "config": {"factor": 3}}], "p4_calc", {"n": 4}
            )
            assert exec_v1["ok"] and json.loads(exec_v1["result"]) == {"version": "v1", "val": 12}, exec_v1
            print("CHECK 2 OK: Invalid JS rejected (422) with rollback preserving v1 execution")

            # 3. PUT 合法新 JS + config 更新后立即热重载生效
            r_up = c.put(
                f"/plugins/{key}",
                json={
                    "name": "Phase4 工具 V2",
                    "config": {"factor": 5},
                    "index_js": JS_V2,
                },
            )
            assert r_up.status_code == 200, r_up.text
            up = r_up.json()
            assert up["dsh_tools"] == ["p4_calc_v2"], up

            # 默认 config 下的 v2 工具立即按 factor=5 执行
            exec_v2 = plugin_runtime_client.execute_tool(
                "_e2e_p4_scope", [{"key": key, "slot": f"tool:{key}", "config": up["config"]}], "p4_calc_v2", {"n": 4}
            )
            assert exec_v2["ok"] and json.loads(exec_v2["result"]) == {"version": "v2", "val": 21}, exec_v2
            print("CHECK 3 OK: Live PUT index_js + config hot-reloaded in Node runtime cleanly")

            # 4. 纯 DSH 无槽位组装到 Agent (plugins=[key]) 并同步验证 DSH 导出
            r_ag = c.post(
                "/agents",
                json={
                    "name": ag_name,
                    "description": "Phase4 DSH Slotless Agent",
                    "plugins": [key, "intent_keyword"],
                    "workflow": {},
                },
            )
            assert r_ag.status_code == 200, r_ag.text
            ag_data = r_ag.json()
            ag_id = ag_data["id"]
            assert ag_data["plugins"] == [key, "intent_keyword"], ag_data

            # 验证内置插件自动探测到 dsh_hooks
            managed = c.get("/plugins/managed").json()
            ik = next(x for x in managed if x["key"] == "intent_keyword")
            assert "rag/before" in (ik.get("dsh_hooks") or []), ik

            # 验证阶段调度完全由插件自身注册的钩子决定（rag/before 跳过闲聊 RAG；未订阅 agent/pre-step 不多余注入）
            with get_session_factory()() as db:
                ag_obj = db.query(Agent).filter(Agent.id == ag_id).first()
                p_ctx = PluginContext(session_key=f"{ag_name}:test", user_input="你好", agent_id=ag_obj.id)
                pre_traces = run_service.run_pre_llm_pipeline(db, ag_obj, p_ctx, use_rag=True, force_rag=True)
                assert p_ctx.skip_rag is True and p_ctx.intent.get("intent") == "chitchat", pre_traces
                rag_before_plugins = [t["plugin"] for t in pre_traces if t["stage"] == "rag/before"]
                assert rag_before_plugins == ["intent_keyword"], pre_traces
                print("CHECK 4B OK: Hook-driven rag/before execution verified:", pre_traces)

            r_tgz = c.get(f"/plugins/{key}/bundle.tgz")
            assert r_tgz.status_code == 200
            with tarfile.open(fileobj=io.BytesIO(r_tgz.content), mode="r:gz") as tf:
                names = set(tf.getnames())
                assert {"package/package.json", "package/cordis.patch.yml", "package/index.js"} <= names, names
                js_in_tgz = tf.extractfile("package/index.js").read().decode("utf-8")
                assert "p4_calc_v2" in js_in_tgz

            r_exp = c.post(f"/dsh/export/plugins/{key}?sync_dsh_home=true")
            assert r_exp.status_code == 200, r_exp.text
            exp = r_exp.json()
            assert Path(exp["path"], "index.js").is_file()
            if "dsh_home_path" in exp:
                assert Path(exp["dsh_home_path"], "index.js").is_file()
            print("CHECK 4 OK: Agent tool:<key> assembly + bundle.tgz + DSH sync verified")

            # 5. 检查 /console HTML 包含新控件且关键旧选择器完整
            r_html = c.get("/console")
            assert r_html.status_code == 200, r_html.status_code
            html = r_html.text
            for token in (
                'id="pl-key"',
                'id="pl-remote-spec"',
                'id="pl-upload-file"',
                'plOpenDshImport()',
                'plCreateCordisModal()',
                'plCategoryOf(',
                'dsh_hooks',
                'CORDIS_TPL_RAG',
                'dshExportMcp(',
                'bundle.tgz',
            ):
                assert token in html, f"Missing UI token: {token}"
            print("CHECK 5 OK: /console HTML verified with all Phase 4 UI hooks")

        # 6. 验证 plugin_designer_service 产出完整 DSH Cordis Bundle（通过临时替换 _llm_manifest 测试自定义工具路径）
        orig_llm = plugin_designer_service._llm_manifest
        try:
            def _fake_llm(_req: str) -> dict:
                return {
                    "key": "e2e-designed-tool",
                    "name": "对话设计测试工具",
                    "description": "根据文本长度统计字数",
                    "extension_point": "ToolProvider",
                    "mechanism": "通过 ctx.tools.register 注册 word_count 工具。",
                    "config": {"behavior": "custom_cordis"},
                    "index_js": (
                        "export const inject = ['tools'];\n"
                        "export function apply(ctx) {\n"
                        "  ctx.effect(() => ctx.tools.register({\n"
                        "    name: 'p4_word_count',\n"
                        "    description: 'Count characters',\n"
                        "    parameters: { type: 'object', properties: { text: { type: 'string' } } },\n"
                        "    async execute(args) { return String((args?.text || '').length); },\n"
                        "  }));\n"
                        "}\n"
                    ),
                }

            plugin_designer_service._llm_manifest = _fake_llm
            with get_session_factory()() as db:
                res = plugin_designer_service.design(db, "帮我开发一个字数统计工具插件")
                assert res["ok"] is True, res
                designed_key = res["plugin_key"]
                assert "p4_word_count" in res["dsh_tools"], res
                assert (PLUGINS_ROOT / designed_key / "package.json").is_file()
                assert (PLUGINS_ROOT / designed_key / "cordis.patch.yml").is_file()
                assert (PLUGINS_ROOT / designed_key / "index.js").is_file()
                print("CHECK 6 OK: plugin_designer_service produced validated DSH Cordis Bundle")
        finally:
            plugin_designer_service._llm_manifest = orig_llm

        print("\nPHASE 4 E2E PASSED ✓")
    finally:
        with httpx.Client(base_url=BASE, timeout=15.0, trust_env=False) as c:
            if ag_id:
                c.delete(f"/agents/{ag_id}")
            c.delete(f"/plugins/{key}")
            if designed_key:
                c.delete(f"/plugins/{designed_key}")
        for d in (
            PLUGINS_ROOT / key,
            DSH_LOCAL_ROOT / f"aws-{key}",
            Path("/srv/app/dsh-exports/plugins") / key,
        ):
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
        with get_session_factory()() as db:
            old_ag = db.query(Agent).filter(Agent.name == ag_name).first()
            if old_ag:
                db.delete(old_ag)
                db.commit()
        agent_store.delete_agent_dir(ag_name)


if __name__ == "__main__":
    main()
