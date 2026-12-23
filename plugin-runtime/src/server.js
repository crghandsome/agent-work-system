import fs from 'node:fs';
import http from 'node:http';
import { register as registerModuleHook } from 'node:module';
import path from 'node:path';
import { runWaterfall } from './cordis_kernel.js';
import { clearMountCache, inspectBundleDir, mountAgentPlugins } from './bundle_loader.js';
import { GlobalDshHost } from './global_host.js';
import { installBundle, scanDshHome } from './installer.js';

// Intercept DSH host peer specifiers (@deepseek-ai/*, @earendil-works/pi-ai) before loading plugins
registerModuleHook('./dsh_module_hooks.js', import.meta.url);

const PORT = Number(process.env.PORT || 8095);
const PLUGINS_DIR = path.resolve(process.env.PLUGINS_DIR || '/srv/data/artifacts/plugins');
const STORAGE_DIR = path.resolve(process.env.STORAGE_DIR || '/srv/data/artifacts/plugin-storage');
const DSH_HOME = path.resolve(process.env.DSH_HOME || '/dsh-home');

fs.mkdirSync(PLUGINS_DIR, { recursive: true });
fs.mkdirSync(STORAGE_DIR, { recursive: true });

const globalHost = new GlobalDshHost({ pluginsDir: PLUGINS_DIR, storageDir: STORAGE_DIR });

function sendJson(res, status, data) {
  const body = JSON.stringify(data);
  res.writeHead(status, {
    'content-type': 'application/json; charset=utf-8',
    'content-length': Buffer.byteLength(body),
  });
  res.end(body);
}

async function readJsonBody(req) {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  const raw = Buffer.concat(chunks).toString('utf-8').trim();
  if (!raw) return {};
  return JSON.parse(raw);
}

function collectMountedCapabilities(mounts) {
  const tools = [];
  const restricted = new Set();
  const hooks = new Set();
  const sections = new Set();
  const active = [];
  const inactive = [];
  const errors = [];

  for (const m of mounts) {
    if (m.status === 'active' && m.host) {
      active.push(m.key);
      for (const t of m.host.tools) {
        tools.push({
          name: t.name,
          description: t.description,
          parameters: t.parameters,
          plugin_key: m.key,
        });
      }
      for (const r of m.host.getRestrictedToolNames()) {
        restricted.add(r);
      }
      for (const ev of m.host.listeners.keys()) {
        hooks.add(ev);
      }
      if (m.host.guards?.length) hooks.add('tools/guard');
      if (m.host.restrictions?.length) hooks.add('tools/restrict');
      for (const sec of (m.host.sections || [])) {
        if (sec?.name) sections.add(sec.name);
      }
    } else if (m.status === 'inactive') {
      inactive.push({ key: m.key, reason: m.reason || 'inactive' });
    } else if (m.status === 'error') {
      errors.push({ key: m.key, error: m.error || 'unknown error' });
    }
  }
  return {
    tools,
    restricted_tools: [...restricted],
    hooks: [...hooks],
    sections: [...sections],
    active_plugins: active,
    inactive_plugins: inactive,
    errors,
  };
}

function listAllBundles() {
  if (!fs.existsSync(PLUGINS_DIR)) return [];
  const out = [];
  for (const entry of fs.readdirSync(PLUGINS_DIR, { withFileTypes: true })) {
    if (!entry.isDirectory() || entry.name.startsWith('.')) continue;
    const dir = path.join(PLUGINS_DIR, entry.name);
    try {
      out.push(inspectBundleDir(dir));
    } catch {
      // skip non-bundle folders
    }
  }
  return out;
}

function listenersFor(host, names) {
  const out = [];
  for (const n of names) {
    const list = host.listeners.get(n);
    if (list && list.length) out.push(...list);
  }
  return out;
}

function buildPreState(context, agentScope) {
  return {
    user_input: String(context.user_input || ''),
    raw_user_input: String(context.raw_user_input || context.user_input || ''),
    zone_d_user_view: String(context.zone_d_user_view || ''),
    zone_d_rag_view: String(context.zone_d_rag_view || ''),
    zone_d_stats: context.zone_d_stats && typeof context.zone_d_stats === 'object' ? { ...context.zone_d_stats } : {},
    zone_d_budget: Number(context.zone_d_budget || 0),
    active_model: String(context.model || context.active_model || ''),
    agent_id: String(context.agent_id || ''),
    session_key: String(context.session_key || agentScope),
    intent: context.intent && typeof context.intent === 'object' ? { ...context.intent } : {},
    memory: Array.isArray(context.memory) ? [...context.memory] : [],
    retrieved_chunks: Array.isArray(context.retrieved_chunks) ? [...context.retrieved_chunks] : [],
    injected_system: String(context.injected_system || ''),
    history_input: Array.isArray(context.history_input) ? context.history_input : [],
    hot_history: Array.isArray(context.hot_history) ? context.hot_history : null,
    skip_rag: Boolean(context.skip_rag),
    rag_top_k: context.rag_top_k || null,
    compressed: Boolean(context.compressed),
    _intent_done: Boolean(context._intent_done),
    block: false,
    block_message: '',
  };
}

function mergePrePatch(state, nextState, pluginResult) {
  if (nextState.intent && typeof nextState.intent === 'object') state.intent = nextState.intent;
  if (Array.isArray(nextState.memory)) state.memory = nextState.memory;
  if (Array.isArray(nextState.retrieved_chunks)) state.retrieved_chunks = nextState.retrieved_chunks;
  if (Array.isArray(nextState.hot_history)) state.hot_history = nextState.hot_history;
  if (typeof nextState.skip_rag === 'boolean') state.skip_rag = nextState.skip_rag;
  if (nextState.skipRag !== undefined) state.skip_rag = Boolean(nextState.skipRag);
  if (Number.isFinite(Number(nextState.rag_top_k)) && Number(nextState.rag_top_k) > 0) {
    state.rag_top_k = Number(nextState.rag_top_k);
  }
  if (Number.isFinite(Number(nextState.ragTopK)) && Number(nextState.ragTopK) > 0) {
    state.rag_top_k = Number(nextState.ragTopK);
  }
  if (typeof nextState.compressed === 'boolean') state.compressed = nextState.compressed;
  if (typeof nextState._intent_done === 'boolean') state._intent_done = nextState._intent_done;
  if (typeof nextState.raw_user_input === 'string' && nextState.raw_user_input) {
    state.raw_user_input = nextState.raw_user_input;
  }
  if (typeof nextState.zone_d_user_view === 'string' && nextState.zone_d_user_view !== state.zone_d_user_view) {
    state.zone_d_user_view = nextState.zone_d_user_view;
  }
  if (typeof nextState.zone_d_rag_view === 'string' && nextState.zone_d_rag_view !== state.zone_d_rag_view) {
    state.zone_d_rag_view = nextState.zone_d_rag_view;
  }
  if (nextState.zone_d_stats && typeof nextState.zone_d_stats === 'object' && Object.keys(nextState.zone_d_stats).length) {
    state.zone_d_stats = nextState.zone_d_stats;
  }
  if (typeof nextState.injected_system === 'string' && nextState.injected_system !== state.injected_system) {
    state.injected_system = nextState.injected_system;
  }
  if (nextState.block) {
    state.block = true;
    state.block_message = String(nextState.block_message || '请求已被插件拦截');
    pluginResult.block = true;
    pluginResult.block_message = state.block_message;
  }
  if (nextState.plugin_trace && typeof nextState.plugin_trace === 'object') {
    Object.assign(pluginResult, nextState.plugin_trace);
  }
}

async function handleHook({ agent_scope = 'default', plugins = [], hook = 'before_llm', context = {}, hook_data = {} }) {
  const mounts = await mountAgentPlugins({
    pluginsDir: PLUGINS_DIR,
    storageDir: STORAGE_DIR,
    agentScope: agent_scope,
    plugins,
  });
  const caps = collectMountedCapabilities(mounts);
  const traces = [];

  if (hook === 'before_rag' || hook === 'after_rag') {
    const evNames = hook === 'before_rag' ? ['rag/before', 'before_rag'] : ['rag/after', 'after_rag'];
    const state = buildPreState(context, agent_scope);
    for (const m of mounts) {
      if (m.status !== 'active' || !m.host) continue;
      const evListeners = listenersFor(m.host, evNames);
      if (!evListeners.length) continue;
      const pluginResult = { hook };
      const nextState = await runWaterfall(evListeners, state);
      mergePrePatch(state, nextState, pluginResult);
      traces.push({ plugin: m.key, slot: m.slot, result: pluginResult });
      if (state.block) break;
    }
    return { ...state, ...caps, traces };
  }

  if (hook === 'before_llm') {
    const state = buildPreState(context, agent_scope);
    const traceByMount = new Map();

    for (const m of mounts) {
      if (m.status !== 'active' || !m.host) continue;
      const preListeners = listenersFor(m.host, ['agent/pre-step', 'before_llm']);
      if (!preListeners.length) continue;
      const pluginResult = { hook: 'before_llm' };
      const nextState = await runWaterfall(preListeners, state);
      mergePrePatch(state, nextState, pluginResult);
      traceByMount.set(m, pluginResult);
      if (state.block) break;
    }

    const allSections = [];
    if (!state.block) {
      for (const m of mounts) {
        if (m.status !== 'active' || !m.host) continue;
        const assembled = await m.host.systemPrompt.assemble(state);
        if (assembled.length) {
          for (const sec of assembled) allSections.push(sec);
          const pluginResult = traceByMount.get(m) || { hook: 'before_llm' };
          pluginResult.sections = assembled.map((s) => s.name);
          traceByMount.set(m, pluginResult);
        }
      }
      if (allSections.length) {
        allSections.sort((a, b) => (a.order ?? 5000) - (b.order ?? 5000));
        const joined = allSections.map((s) => s.text).join('\n\n');
        state.injected_system = state.injected_system ? `${state.injected_system}\n\n${joined}` : joined;
      }
    }

    for (const m of mounts) {
      const tr = traceByMount.get(m);
      if (tr) traces.push({ plugin: m.key, slot: m.slot, result: tr });
    }
    return { ...state, ...caps, traces };
  }

  if (hook === 'before_tool') {
    const toolName = String(hook_data.tool || '');
    let args = hook_data.args && typeof hook_data.args === 'object' ? { ...hook_data.args } : {};
    let block = false;
    let blockMessage = '';

    // 1. restrict check
    for (const m of mounts) {
      if (m.status !== 'active' || !m.host) continue;
      const restricted = m.host.getRestrictedToolNames([toolName]);
      if (restricted.includes(toolName)) {
        block = true;
        blockMessage = `工具「${toolName}」已被插件 ${m.key} 禁用`;
        traces.push({ plugin: m.key, slot: m.slot, result: { restricted: true, tool: toolName, block: true } });
        break;
      }
      // 2. synchronous guard check
      const gRes = m.host.runGuards({ tool: toolName, args, context });
      if (gRes.block) {
        block = true;
        blockMessage = gRes.block_message;
        traces.push({ plugin: m.key, slot: m.slot, result: { guard: true, tool: toolName, ...gRes } });
        break;
      }
      // 3. tools/pre-execute waterfall
      const preTool = listenersFor(m.host, ['tools/pre-execute', 'before_tool']);
      if (preTool.length) {
        const res = await runWaterfall(preTool, { tool: toolName, args, context, block: false, block_message: '' });
        if (res.args && typeof res.args === 'object') args = res.args;
        const tOut = { hook: 'before_tool', tool: toolName };
        if (res.block) {
          block = true;
          blockMessage = String(res.block_message || `工具「${toolName}」被插件 ${m.key} 拦截`);
          tOut.block = true;
          tOut.block_message = blockMessage;
        }
        traces.push({ plugin: m.key, slot: m.slot, result: tOut });
        if (block) break;
      }
    }
    return { block, block_message: blockMessage, args, traces };
  }

  if (hook === 'after_tool') {
    const toolName = String(hook_data.tool || '');
    const args = hook_data.args && typeof hook_data.args === 'object' ? { ...hook_data.args } : {};
    let observation = String(hook_data.observation || '');
    let block = false;
    let blockMessage = '';
    const ctxCopy = context && typeof context === 'object' ? { ...context } : {};

    for (const m of mounts) {
      if (m.status !== 'active' || !m.host) continue;
      const postTool = listenersFor(m.host, ['tools/post-execute', 'after_tool']);
      if (postTool.length) {
        const res = await runWaterfall(postTool, {
          tool: toolName,
          args,
          observation,
          context: ctxCopy,
          block: false,
          block_message: '',
        });
        if (typeof res.observation === 'string') observation = res.observation;
        if (res.zone_d_stats && typeof res.zone_d_stats === 'object') {
          ctxCopy.zone_d_stats = res.zone_d_stats;
        }
        const tOut = { hook: 'after_tool', tool: toolName };
        if (res.redacted_count) tOut.redacted_count = res.redacted_count;
        if (res.plugin_trace && typeof res.plugin_trace === 'object') {
          Object.assign(tOut, res.plugin_trace);
        }
        if (res.block) {
          block = true;
          blockMessage = String(res.block_message || '工具返回结果触发安全策略拦截');
          tOut.block = true;
          tOut.block_message = blockMessage;
        }
        traces.push({ plugin: m.key, slot: m.slot, result: tOut });
      }
      const obsListeners = listenersFor(m.host, ['tools/result']);
      for (const fn of obsListeners) {
        try {
          await fn({ tool: toolName, args, observation, block, context: ctxCopy });
        } catch (err) {
          console.error(`[plugin:${m.key}] tools/result error:`, err);
        }
      }
      if (block) break;
    }
    return { block, block_message: blockMessage, observation, zone_d_stats: ctxCopy.zone_d_stats || null, traces };
  }

  if (hook === 'after_llm') {
    let answer = String(hook_data.answer || '');
    let block = false;
    let blockMessage = '';

    for (const m of mounts) {
      if (m.status !== 'active' || !m.host) continue;
      const afterLlm = listenersFor(m.host, ['agent/after-llm', 'after_llm']);
      if (afterLlm.length) {
        const res = await runWaterfall(afterLlm, {
          answer,
          user_input: String(context.user_input || ''),
          tool_digest: Array.isArray(hook_data.tool_digest) ? hook_data.tool_digest : [],
          model: String(hook_data.model || context.model || ''),
          context,
          block: false,
          block_message: '',
        });
        if (typeof res.answer === 'string') answer = res.answer;
        const tOut = { hook: 'after_llm' };
        if (res.redacted_count) tOut.redacted_count = res.redacted_count;
        if (res.saved !== undefined) tOut.saved = res.saved;
        if (res.total_stored !== undefined) tOut.total_stored = res.total_stored;
        if (res.facts_saved !== undefined) tOut.facts_saved = res.facts_saved;
        if (res.deduped !== undefined) tOut.deduped = res.deduped;
        if (res.mode !== undefined) tOut.mode = res.mode;
        if (res.plugin_trace && typeof res.plugin_trace === 'object') {
          Object.assign(tOut, res.plugin_trace);
        }
        if (res.block) {
          block = true;
          blockMessage = String(res.block_message || '回答触发安全策略拦截');
          tOut.block = true;
          tOut.block_message = blockMessage;
        }
        traces.push({ plugin: m.key, slot: m.slot, result: tOut });
        if (block) break;
      }
    }
    return { block, block_message: blockMessage, answer, traces };
  }

  throw new Error(`Unsupported hook: ${hook}`);
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url || '/', `http://127.0.0.1:${PORT}`);
  try {
    if (url.pathname === '/webserver' || url.pathname.startsWith('/webserver/')) {
      const stripped = url.pathname.slice('/webserver'.length) || '/';
      const targetUrlPath = `${stripped.startsWith('/') ? stripped : `/${stripped}`}${url.search}`;
      await globalHost.dispatchWebRequest(req, res, targetUrlPath);
      return;
    }

    if (req.method === 'GET' && url.pathname === '/health') {
      return sendJson(res, 200, {
        status: 'ok',
        runtime: 'dsh-cordis-node',
        node: process.version,
        plugins_dir: PLUGINS_DIR,
        global_reconciled: globalHost.reconciledOnce,
      });
    }

    if (req.method === 'GET' && url.pathname === '/bundles') {
      await globalHost.ensureReconciled();
      const caps = await globalHost.getCapabilitiesSummary();
      const bundles = listAllBundles().map((b) => ({
        ...b,
        ...(caps.plugin_states?.[b.key] || {}),
      }));
      return sendJson(res, 200, { bundles });
    }

    if (req.method === 'GET' && url.pathname === '/global/capabilities') {
      return sendJson(res, 200, await globalHost.getCapabilitiesSummary());
    }

    if (req.method === 'POST' && url.pathname === '/global/reconcile') {
      const body = await readJsonBody(req);
      await globalHost.reconcile({
        force: Boolean(body.force),
        targetKey: String(body.target_key || ''),
      });
      return sendJson(res, 200, await globalHost.getCapabilitiesSummary());
    }

    if (req.method === 'GET' && url.pathname === '/llm/models') {
      return sendJson(res, 200, { models: await globalHost.listAllModels() });
    }

    if (req.method === 'POST' && url.pathname === '/llm/v1/chat/completions') {
      const body = await readJsonBody(req);
      await globalHost.handleLlmChatCompletion(body, res, req);
      return;
    }

    if (req.method === 'GET' && url.pathname === '/commands') {
      return sendJson(res, 200, { commands: await globalHost.listCommands() });
    }

    if (req.method === 'POST' && url.pathname === '/commands/execute') {
      const body = await readJsonBody(req);
      return sendJson(res, 200, await globalHost.executeCommand(body.name, body.raw_input || '', body));
    }

    if (req.method === 'POST' && url.pathname === '/web/search') {
      await globalHost.ensureReconciled();
      const body = await readJsonBody(req);
      const result = await globalHost.sharedServices.web.search({
        query: String(body.query || ''),
        maxResults: Number(body.max_results || body.maxResults || 8),
        ...(body.llm_provider ? { llmProvider: String(body.llm_provider) } : {}),
      });
      return sendJson(res, 200, result);
    }

    if (req.method === 'GET' && url.pathname === '/settings') {
      await globalHost.ensureReconciled();
      return sendJson(res, 200, { namespaces: globalHost.sharedServices.settings.describe() });
    }

    if (req.method === 'POST' && url.pathname === '/settings/mutate') {
      await globalHost.ensureReconciled();
      const body = await readJsonBody(req);
      const result = await globalHost.sharedServices.settings.mutate(
        body.ns,
        body.ops || [],
        body.expected_revision,
      );
      return sendJson(res, 200, result);
    }

    if (req.method === 'GET' && url.pathname === '/dsh/installed') {
      const installedKeys = new Set(listAllBundles().map((b) => b.key));
      return sendJson(res, 200, {
        dsh_home: DSH_HOME,
        exists: fs.existsSync(DSH_HOME),
        bundles: scanDshHome(DSH_HOME, installedKeys),
      });
    }

    if (req.method === 'POST' && url.pathname === '/bundles/install') {
      const body = await readJsonBody(req);
      const resDesc = await installBundle({
        pluginsDir: PLUGINS_DIR,
        dshHomeDir: DSH_HOME,
        source_type: body.source_type,
        target: body.target,
        key_override: body.key_override || '',
        overwrite: Boolean(body.overwrite),
      });
      await globalHost.reconcile({
        force: true,
        targetKey: String(resDesc?.key || ''),
      });
      return sendJson(res, 200, resDesc);
    }

    if (req.method === 'POST' && url.pathname === '/bundles/inspect') {
      const body = await readJsonBody(req);
      if (!body.dir) return sendJson(res, 422, { error: 'dir is required' });
      return sendJson(res, 200, inspectBundleDir(String(body.dir)));
    }

    if (req.method === 'POST' && url.pathname === '/runtime/resolve-agent') {
      const body = await readJsonBody(req);
      const mounts = await mountAgentPlugins({
        pluginsDir: PLUGINS_DIR,
        storageDir: STORAGE_DIR,
        agentScope: String(body.agent_scope || 'default'),
        plugins: Array.isArray(body.plugins) ? body.plugins : [],
      });
      const baseCaps = collectMountedCapabilities(mounts);
      await globalHost.ensureReconciled();
      const globalCaps = await globalHost.getCapabilitiesSummary();
      for (const m of mounts) {
        if (m.delegatedToGlobal) {
          const st = globalCaps.plugin_states?.[m.key];
          if (st) {
            for (const tName of st.dsh_tools || []) {
              const gt = globalHost.globalTools.get(tName);
              if (gt && !baseCaps.tools.some((x) => x.name === gt.name)) {
                baseCaps.tools.push({
                  name: gt.name,
                  description: gt.description,
                  parameters: gt.parameters,
                  plugin_key: m.key,
                });
              }
            }
          }
        }
      }
      return sendJson(res, 200, baseCaps);
    }

    if (req.method === 'POST' && url.pathname === '/runtime/hook') {
      const body = await readJsonBody(req);
      const result = await handleHook(body);
      return sendJson(res, 200, result);
    }

    if (req.method === 'POST' && url.pathname === '/runtime/tool/execute') {
      const body = await readJsonBody(req);
      const toolName = String(body.tool_name || '');
      if (!toolName) return sendJson(res, 422, { ok: false, error: 'tool_name is required' });
      const mounts = await mountAgentPlugins({
        pluginsDir: PLUGINS_DIR,
        storageDir: STORAGE_DIR,
        agentScope: String(body.agent_scope || 'default'),
        plugins: Array.isArray(body.plugins) ? body.plugins : [],
      });
      for (const m of mounts) {
        if (m.status !== 'active' || !m.host) continue;
        const t = m.host.tools.find((x) => x.name === toolName);
        if (t && typeof t.execute === 'function') {
          const result = await t.execute(body.args || {}, {
            agentScope: String(body.agent_scope || 'default'),
            context: body.context || {},
          });
          return sendJson(res, 200, {
            ok: true,
            plugin_key: m.key,
            result: typeof result === 'string' ? result : JSON.stringify(result),
          });
        }
      }
      await globalHost.ensureReconciled();
      const gt = globalHost.globalTools.get(toolName);
      if (gt && typeof gt.execute === 'function') {
        const result = await gt.execute(body.args || {}, {
          agentScope: String(body.agent_scope || 'default'),
          context: body.context || {},
        });
        return sendJson(res, 200, {
          ok: true,
          plugin_key: gt.pluginKey || 'global',
          result: typeof result === 'string' ? result : JSON.stringify(result),
        });
      }
      return sendJson(res, 404, { ok: false, error: `Plugin tool not found: ${toolName}` });
    }

    if (req.method === 'POST' && url.pathname === '/runtime/reload') {
      const body = await readJsonBody(req);
      clearMountCache(body.agent_scope ? String(body.agent_scope) : '');
      await globalHost.reconcile({
        force: Boolean(body.force),
        targetKey: String(body.target_key || ''),
      });
      return sendJson(res, 200, { ok: true });
    }

    return sendJson(res, 404, { error: 'Not Found' });
  } catch (err) {
    console.error('[plugin-runtime] error:', err);
    const code = Number(err?.statusCode) || 500;
    return sendJson(res, code, { error: err?.message || String(err) });
  }
});

server.listen(PORT, '0.0.0.0', () => {
  console.log(`[plugin-runtime] DSH Cordis Node runtime listening on :${PORT}, plugins=${PLUGINS_DIR}`);
  globalHost.reconcile().catch((err) => {
    console.error('[plugin-runtime] initial global reconcile failed:', err);
  });
});
