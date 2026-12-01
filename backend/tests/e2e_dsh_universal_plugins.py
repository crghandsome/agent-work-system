"""通用 DSH 插件全能力端到端集成测试：

验证任意类别的标准 DSH 插件（不限于 Agent 钩子）接入后即装即用：
1. installer.js 对纯 TypeScript 源码仓库自动用 esbuild 编译（src/index.ts -> lib/index.js），且保留原生 package.json；
2. sync_plugin_to_disk 在启停/更新时绝不覆盖第三方包名与源码目录；
3. ctx.llm.registerAdapter + @deepseek-ai/dsh-llm + @deepseek-ai/schemastery(.volatile)：
   注册的模型直接出现在 GET /models 中，且通过聊天模型选择器转发执行并支持 reasoning/usage；
4. ctx.commands.register：智能对话输入 `/uniping ...` 直接命中命令处理器；
5. ctx.web.registerSearchProvider：自动挂载为平台 web_search 工具并可执行；
6. ctx.webServer.register：挂载的 HTTP 路由经 /plugins/{key}/{subpath} 代理可达；
7. ctx.settings.mutate：volatile 热更新触发 loader/volatile-update 且实时生效。
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import get_session_factory
from app.services import plugin_runtime_client, tool_registry

BASE = "http://127.0.0.1:8000"
PLUGINS_ROOT = Path("/srv/data/artifacts/plugins")

PKG_JSON = {
    "name": "e2e-dsh-universal",
    "version": "1.2.3",
    "description": "Universal DSH multi-capability E2E test plugin",
    "author": "e2e",
    "type": "module",
    "main": "./lib/index.js",
    "exports": {".": {"default": "./lib/index.js"}},
    "dependencies": {"@deepseek-ai/schemastery": "3.19.0"},
}

TS_SOURCE = """import z from '@deepseek-ai/schemastery'
import { LlmAdapter, createUserMessage } from '@deepseek-ai/dsh-llm'

export const name = '__PLUGIN_KEY__'
export const inject = ['llm', 'settings', 'commands', 'web', 'webServer', 'tools']

export const Config = z.object({
  prefix: (z.string().default('v1') as any).volatile(),
  greeting: z.string().default('hello'),
})

class UniTestAdapter extends LlmAdapter {
  private readonly getPrefix: () => string
  constructor(getPrefix: () => string) {
    super()
    this.getPrefix = getPrefix
  }
  override providerInfo(provider: string) {
    return { id: provider, name: 'UniTest Provider' }
  }
  override async listModels(provider: string) {
    return [{ provider, id: 'uni-alpha', name: 'Uni Alpha 1.0', inputModalities: ['text'] }]
  }
  override async resolveModel(provider: string, model: string) {
    return {
      provider,
      id: model,
      name: 'Uni Alpha 1.0',
      inputModalities: ['text'],
      context: { contextWindow: 128000 },
    }
  }
  override async *stream(options: any) {
    const u = createUserMessage('ok')
    void u
    const lastUser = [...(options.messages || [])].reverse().find((m: any) => m.role === 'user')
    const txt = Array.isArray(lastUser?.content)
      ? lastUser.content.map((b: any) => b?.text || '').join('')
      : String(lastUser?.content || '')
    yield { type: 'reasoning-delta', text: 'uni-thinking-step' }
    yield { type: 'text-delta', text: `[UNI-REPLY:${this.getPrefix()}:${txt.trim().slice(-24)}]` }
    yield { type: 'usage', usage: { inputTokens: 12, outputTokens: 8, totalTokens: 20 } }
    yield { type: 'finish', reason: { kind: 'stop' } }
  }
}

export function apply(ctx: any, config: any) {
  const getPrefix = (): string => {
    const raw = config?.prefix
    return typeof raw?.get === 'function' ? String(raw.get()) : String(raw || 'v1')
  }

  ctx.effect(() => {
    const relAdapter = ctx.llm.registerAdapter(['uni-test'], new UniTestAdapter(getPrefix))
    const relDir = ctx.llm.registerConfigurableProviders([
      { provider: 'uni-test', displayName: 'UniTest Provider', settingsNs: '__PLUGIN_KEY__' },
    ])
    const relCmd = ctx.commands.register({
      name: 'uniping',
      description: 'Universal plugin ping command',
      input: { hint: '<msg>' },
      handler: ({ rawInput }: any) => ({ kind: 'success', text: `PONG(${getPrefix()}): ${rawInput || 'empty'}` }),
    })
    const relSearch = ctx.web.registerSearchProvider({
      id: 'uni-search',
      title: 'UniTest Search',
      available: () => true,
      async search(req: any) {
        return {
          content: `Search summary for ${req.query} (${getPrefix()})`,
          sources: [{ title: 'UniDoc', url: 'https://example.invalid/doc', snippet: `hit:${req.query}` }],
          truncated: false,
        }
      },
    })
    const relWeb = ctx.webServer.register({
      kind: 'exact',
      path: '/plugins/__PLUGIN_KEY__/ping',
      handler: (_req: any, res: any) => {
        const payload = JSON.stringify({ ok: true, prefix: getPrefix() })
        res.writeHead(200, { 'content-type': 'application/json; charset=utf-8' })
        res.end(payload)
      },
    })
    const relTool = ctx.tools.register({
      name: 'uni_global_tool',
      description: 'Global DSH tool exposed without agent binding',
      parameters: { type: 'object', properties: { v: { type: 'string' } } },
      async execute(args: any) {
        return JSON.stringify({ echoed: args?.v || '', prefix: getPrefix() })
      },
    })
    return () => {
      relAdapter?.()
      relDir?.()
      relCmd?.()
      relSearch?.()
      relWeb?.()
      relTool?.()
    }
  })
}
"""


def main() -> None:
    key = f"e2e-dsh-uni-{uuid.uuid4().hex[:6]}"
    pkg_json = {**PKG_JSON, "name": key}
    ts_source = TS_SOURCE.replace("__PLUGIN_KEY__", key)
    tmp_src = Path(f"/tmp/_e2e_uni_src_{key}")
    sess_id = ""
    try:
        shutil.rmtree(tmp_src, ignore_errors=True)
        (tmp_src / "src").mkdir(parents=True, exist_ok=True)
        (tmp_src / "package.json").write_text(json.dumps(pkg_json, indent=2), encoding="utf-8")
        (tmp_src / "cordis.patch.yml").write_text(
            f"- insert:\n    - id: {key}\n      name: {key}\n",
            encoding="utf-8",
        )
        (tmp_src / "src" / "index.ts").write_text(ts_source, encoding="utf-8")

        with httpx.Client(base_url=BASE, timeout=45.0, trust_env=False) as c:
            c.delete(f"/plugins/{key}")

            # 1. 安装纯 TS 源码仓库，验证自动 esbuild 编译 & 能力探测
            r = c.post(
                "/plugins/install-local",
                json={"directory": str(tmp_src), "overwrite": True},
            )
            assert r.status_code == 200, r.text
            inst = r.json()
            assert inst["key"] == key
            assert (PLUGINS_ROOT / key / "lib" / "index.js").is_file(), "TS entry was not built into lib/index.js"
            disk_pkg = json.loads((PLUGINS_ROOT / key / "package.json").read_text(encoding="utf-8"))
            assert disk_pkg["name"] == key, f"package.json overwritten: {disk_pkg}"
            print("CHECK 1 OK: Pure TS bundle compiled via esbuild and native package.json preserved")

            # 2. 停用 -> 启用不得覆盖第三方文件，且实时撤回/恢复模型
            r_off = c.put(f"/plugins/{key}/enabled", json={"enabled": False})
            assert r_off.status_code == 200, r_off.text
            models_off = c.get("/models?refresh=true").json()["models"]
            assert not any(m["id"] == "uni-test/uni-alpha" for m in models_off), models_off

            r_on = c.put(f"/plugins/{key}/enabled", json={"enabled": True})
            assert r_on.status_code == 200, r_on.text
            disk_pkg_after = json.loads((PLUGINS_ROOT / key / "package.json").read_text(encoding="utf-8"))
            assert disk_pkg_after["name"] == key, disk_pkg_after
            assert (PLUGINS_ROOT / key / "lib" / "index.js").is_file()
            models_on = c.get("/models?refresh=true").json()["models"]
            hit_m = next((m for m in models_on if m["id"] == "uni-test/uni-alpha"), None)
            assert hit_m and hit_m["provider"] == "UniTest Provider", models_on
            print("CHECK 2 OK: Non-destructive toggle sync + live GET /models visibility")

            # 3. 验证 ctx.webServer 代理 HTTP 路由 & ctx.commands 斜杠命令 & ctx.settings volatile 热变更
            r_web = c.get(f"/plugins/{key}/ping")
            assert r_web.status_code == 200 and r_web.json() == {"ok": True, "prefix": "v1"}, r_web.text

            r_mut = c.post(
                "/plugins/dsh-settings/mutate",
                json={"ns": key, "ops": [{"op": "set", "path": ["prefix"], "value": "v2"}]},
            )
            assert r_mut.status_code == 200, r_mut.text
            r_web2 = c.get(f"/plugins/{key}/ping")
            assert r_web2.status_code == 200 and r_web2.json()["prefix"] == "v2", r_web2.text
            print("CHECK 3 OK: ctx.webServer proxy route + ctx.settings.mutate volatile update")

            # 4. 智能对话：验证 /uniping 斜杠命令 + 选 uni-test/uni-alpha 模型直接对话
            r_sess = c.post("/orchestrator/sessions")
            assert r_sess.status_code == 200, r_sess.text
            sess_id = r_sess.json()["session_id"]

            r_cmd = c.post(f"/orchestrator/sessions/{sess_id}/chat", json={"text": "/uniping check123"})
            assert r_cmd.status_code == 200, r_cmd.text
            assert "PONG(v2): check123" in r_cmd.json()["reply"], r_cmd.json()

            r_chat = c.post(
                f"/orchestrator/sessions/{sess_id}/chat",
                json={"text": "ping_model_now", "model": "uni-test/uni-alpha"},
            )
            assert r_chat.status_code == 200, r_chat.text
            chat_data = r_chat.json()
            assert "[UNI-REPLY:v2:ping_model_now]" in chat_data["reply"], chat_data
            assert "uni-thinking-step" in (chat_data.get("reasoning") or ""), chat_data
            print("CHECK 4 OK: Smart Chat slash command + DSH Model Provider routing & reasoning")

            # 5. 验证 ctx.web.registerSearchProvider -> tool_registry.web_search 与 global tool
            all_tools = tool_registry.list_tools()
            assert any(t["name"] == "web_search" for t in all_tools), all_tools
            assert any(t["name"] == "uni_global_tool" for t in all_tools), all_tools
            with get_session_factory()() as db:
                ws_out = tool_registry.invoke(db, None, "web_search", {"query": "dsh-rocks", "max_results": 5})
                assert "Search summary for dsh-rocks (v2)" in ws_out, ws_out
                gt_out = tool_registry.invoke(db, None, "uni_global_tool", {"v": "abc"})
                assert json.loads(gt_out) == {"echoed": "abc", "prefix": "v2"}, gt_out
            print("CHECK 5 OK: ctx.web search provider + global ctx.tools execution")

        print("\nUNIVERSAL DSH PLUGINS E2E PASSED ✓")
    finally:
        with httpx.Client(base_url=BASE, timeout=15.0, trust_env=False) as c:
            if sess_id:
                c.delete(f"/orchestrator/sessions/{sess_id}")
            c.delete(f"/plugins/{key}")
        shutil.rmtree(tmp_src, ignore_errors=True)
        shutil.rmtree(PLUGINS_ROOT / key, ignore_errors=True)


if __name__ == "__main__":
    main()
