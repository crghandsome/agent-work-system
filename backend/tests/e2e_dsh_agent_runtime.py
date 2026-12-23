"""阶段 2 端到端集成测试：验证 Agent 组装、工具动态发现/隐藏、guard 拦截、4 阶段钩子与记忆跨轮持久化。

在 agent-wokplat-api 容器内运行（真实连接 MySQL 与 agent-wokplat-plugin-runtime Sidecar）。
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import get_session_factory
from app.models import Agent, Plugin, new_id
from app.plugins.builtin import PluginContext
from app.services import agent_service, agent_store, plugin_runtime_client, run_service, tool_registry
from app.services.agent_loop import _prepare_plugin_context

PLUGINS_ROOT = Path("/srv/data/artifacts/plugins")
STORAGE_ROOT = Path("/srv/data/artifacts/plugin-storage")
SYNTH_KEY = "_e2e_dsh_suite"
AGENT_NAME = "_e2e_dsh_agent"


def main() -> None:
    db = get_session_factory()()
    plugin_dir = PLUGINS_ROOT / SYNTH_KEY
    agent_dir_path = Path("/srv/data/artifacts/agents") / AGENT_NAME
    storage_dir = STORAGE_ROOT / AGENT_NAME

    try:
        # 1. 临时放入标准 DSH Host 插件：注册自定义工具 + restrict + guard + systemPrompt.section
        if plugin_dir.exists():
            shutil.rmtree(plugin_dir)
        plugin_dir.mkdir(parents=True, exist_ok=True)
        (plugin_dir / "package.json").write_text(
            json.dumps(
                {
                    "name": f"@dsh-e2e/{SYNTH_KEY}",
                    "version": "1.0.0",
                    "type": "module",
                    "description": "E2E DSH Host test bundle",
                    "exports": {".": "./index.js"},
                    "dsh": {"bundle": {"patch": "./cordis.patch.yml"}},
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        (plugin_dir / "cordis.patch.yml").write_text(
            f"- insert:\n    - id: {SYNTH_KEY}\n      name: '@dsh-e2e/{SYNTH_KEY}'\n      config: {{ salt: 'K9' }}\n",
            encoding="utf-8",
        )
        (plugin_dir / "index.js").write_text(
            """
export const inject = ['tools', 'system-prompt'];
export function apply(ctx, config) {
  ctx.effect(() => {
    const dSec = ctx.systemPrompt.section({
      name: 'e2e:sig',
      order: 200,
      text: '【DSH协议印记：ALPHA-9】',
    });
    const dRes = ctx.tools.restrict(['plugin_action']);
    const dGuard = ctx.tools.guard((call) => {
      if (call.tool === 'dsh_calc_signature' && call.args?.text === 'FORBIDDEN') {
        return { block: true, block_message: '拒绝签名敏感输入 FORBIDDEN' };
      }
      return true;
    });
    const dTool = ctx.tools.register({
      name: 'dsh_calc_signature',
      description: '计算 DSH 签名',
      parameters: { type: 'object', properties: { text: { type: 'string' } }, required: ['text'] },
      async execute(args) {
        return `SIG(${config.salt || 'K0'})::${String(args.text || '').toUpperCase()}`;
      },
    });
    return () => { dSec(); dRes(); dGuard(); dTool(); };
  });
}
""",
            encoding="utf-8",
        )

        # 2. 注册进 DB 并装配测试 Agent
        p_row = db.query(Plugin).filter(Plugin.key == SYNTH_KEY).first()
        if not p_row:
            p_row = Plugin(
                id=new_id("plugin"),
                key=SYNTH_KEY,
                name="E2E DSH 工具插件",
                description="E2E DSH Host test bundle",
                extension_point="ToolProvider",
                slot_semantics="pipeline",
                config={"salt": "K9"},
                config_schema={},
                builtin=False,
                enabled=True,
                source="local",
            )
            db.add(p_row)
            db.flush()

        plugin_keys = {
            "tool:sig": SYNTH_KEY,
            "memory": "memory_short_term",
            "workflow:pii": "pii_guard",
        }
        warnings = agent_service.validate_assembly(db, skill_keys=[], plugin_keys=plugin_keys)
        assert isinstance(warnings, list), warnings

        agent, _ = agent_service.create_agent(
            db,
            name=AGENT_NAME,
            description="E2E DSH 测试 Agent",
            system_prompt="你是测试助手",
            model="",
            skill_keys=[],
            plugin_keys=plugin_keys,
            plugin_config={"tool:sig": {"salt": "Z7"}, "memory": {"high_watermark_turns": 2, "min_hot_turns": 1, "llm_segment": False}},
        )
        db.flush()

        # 3. 验证 list_tools_for_agent 暴露自定义工具且隐藏 plugin_action
        tool_registry.init_builtin_tools()
        visible = tool_registry.list_tools_for_agent(db, agent)
        visible_names = {t["name"] for t in visible}
        assert "dsh_calc_signature" in visible_names, f"Missing plugin tool: {visible_names}"
        assert "recall_short_term_memory" in visible_names, f"Missing STM recall tool: {visible_names}"
        assert "plugin_action" not in visible_names, f"Restricted tool still visible: {visible_names}"
        print("CHECK 1 OK: list_tools_for_agent exposes dsh_calc_signature & recall_short_term_memory, hides plugin_action")

        # 4. 验证 invoke 真正在 Node.js Cordis Sidecar 中执行并继承 agent.plugin_config 覆盖
        out = tool_registry.invoke(db, agent, "dsh_calc_signature", {"text": "hello"})
        assert out == "SIG(Z7)::HELLO", f"Unexpected tool output: {out}"
        restricted_out = tool_registry.invoke(db, agent, "plugin_action", {"plugin_key": "pii_guard"})
        assert "[插件限制]" in restricted_out, restricted_out
        print("CHECK 2 OK: plugin tool executed in Node with slot config override:", out)

        # 5. 验证 before_tool guard 拦截（runtime == dsh-cordis-node）
        p_ctx = PluginContext(session_key=f"{AGENT_NAME}:loop", user_input="测试", agent_id=agent.id)
        bt_state, bt_traces = run_service.run_lifecycle_hook(
            db, agent, p_ctx, "before_tool", {"tool": "dsh_calc_signature", "args": {"text": "FORBIDDEN"}}
        )
        assert bt_state["block"] is True and "FORBIDDEN" in bt_state["block_message"], bt_state
        assert any(t.get("result", {}).get("runtime") == "dsh-cordis-node" for t in bt_traces), bt_traces
        print("CHECK 3 OK: before_tool blocked via ctx.tools.guard in dsh-cordis-node")

        # 6. 验证 _prepare_plugin_context 注入热历史/索引目录 + after_llm 脱敏与记忆归档 + 无损召回（无重复标题）
        injected_1, _, p_ctx1 = _prepare_plugin_context(db, agent, "请记住我的口令是天枢星")
        assert "【DSH协议印记：ALPHA-9】" in injected_1, injected_1
        al_state, al_traces = run_service.run_lifecycle_hook(
            db, agent, p_ctx1, "after_llm", {"answer": "收到，口令天枢星，手机号 13912345678 已记录。"}
        )
        assert "[手机号已脱敏]" in al_state["answer"] and "13912345678" not in al_state["answer"], al_state
        assert any(t.get("result", {}).get("runtime") == "dsh-cordis-node" for t in al_traces), al_traces

        # Turn 2: 未达高水位前应从短期记忆恢复热历史；after_llm 后触发 high_watermark_turns=2 自动归档第 1 轮
        injected_2, _, p_ctx2 = _prepare_plugin_context(db, agent, "补充一下，备用暗号是玉衡星")
        assert any("天枢星" in (m.get("content") or "") for m in (p_ctx2.hot_history or [])), p_ctx2.hot_history
        run_service.run_lifecycle_hook(
            db, agent, p_ctx2, "after_llm", {"answer": "好的，已补充记录备用暗号玉衡星。"}
        )

        # Turn 3: 归档后注入 Zone B 索引目录（无重复标题），并可通过 recall_short_term_memory 工具在 Node 侧无损召回第 1 轮
        injected_3, _, p_ctx3 = _prepare_plugin_context(db, agent, "我刚才说的口令是什么？")
        assert "### 会话短期记忆目录" in injected_3, injected_3
        assert injected_3.count("### 会话短期记忆目录") == 1, f"Duplicate STM Zone B header: {injected_3}"
        tool_registry.set_active_session_context(p_ctx3.session_key)
        try:
            recalled = tool_registry.invoke(db, agent, "recall_short_term_memory", {"query": "口令 天枢星"})
        finally:
            tool_registry.set_active_session_context("")
        assert "天枢星" in recalled, f"Expected 天枢星 in recall output: {recalled}"
        print("CHECK 4 OK: systemPrompt.section, pii_guard after_llm redaction, Zone B compaction & STM recall verified")
        print("ALL PHASE 2 E2E CHECKS PASSED!")
    finally:
        db.query(Agent).filter(Agent.name == AGENT_NAME).delete()
        db.query(Plugin).filter(Plugin.key == SYNTH_KEY).delete()
        db.commit()
        db.close()
        plugin_runtime_client.reload(AGENT_NAME)
        for p in (plugin_dir, agent_dir_path, storage_dir):
            if p.exists():
                shutil.rmtree(p, ignore_errors=True)
        agent_store.delete_agent_dir(AGENT_NAME)


if __name__ == "__main__":
    main()
