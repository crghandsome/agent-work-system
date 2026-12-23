import fs from 'node:fs';
import path from 'node:path';

export const SUPPORTED_SERVICES = new Set([
  'system-prompt',
  'systemPrompt',
  'tools',
  'rag',
  'storage',
  'storage-domain',
  'storageDomain',
  'agent-loop',
  'settings',
  'llm',
  'webServer',
  'web-server',
  'web',
  'commands',
  'locale',
]);

function normalizeInjectSpec(rawInject) {
  if (Array.isArray(rawInject)) {
    return rawInject.map((x) => String(x)).filter(Boolean);
  }
  if (rawInject && typeof rawInject === 'object') {
    if (Array.isArray(rawInject.required)) {
      return rawInject.required.map((x) => String(x)).filter(Boolean);
    }
    return Object.entries(rawInject)
      .filter(([, meta]) => meta === true || meta?.required !== false)
      .map(([k]) => String(k));
  }
  return [];
}

function safeSegment(raw, fallback = 'default') {
  const s = String(raw || '').replace(/[^a-zA-Z0-9._\-\u4e00-\u9fff]/g, '_').slice(0, 80);
  return s && s !== '.' && s !== '..' ? s : fallback;
}

function createScopedStorage(storageDir, agentScope, pluginKey) {
  const baseRoot = path.resolve(storageDir);
  const pluginRoot = path.resolve(
    baseRoot,
    safeSegment(agentScope, 'default'),
    safeSegment(pluginKey, 'plugin'),
  );
  if (!pluginRoot.startsWith(baseRoot)) {
    throw new Error(`Invalid storage scope path: ${pluginRoot}`);
  }
  fs.mkdirSync(pluginRoot, { recursive: true });

  const resolveKeyPath = (key, ext = '.json') => {
    const clean = String(key || '').replace(/^\/+/, '');
    const safeName = safeSegment(clean.endsWith(ext) ? clean.slice(0, -ext.length) : clean, 'data') + ext;
    const target = path.resolve(pluginRoot, safeName);
    if (!target.startsWith(pluginRoot)) {
      throw new Error(`Storage path traversal denied: ${key}`);
    }
    return target;
  };

  const readJson = (key, fallback = null) => {
    const p = resolveKeyPath(key);
    if (!fs.existsSync(p)) return fallback;
    try {
      return JSON.parse(fs.readFileSync(p, 'utf-8'));
    } catch {
      return fallback;
    }
  };

  const writeJson = (key, value) => {
    const p = resolveKeyPath(key);
    fs.mkdirSync(path.dirname(p), { recursive: true });
    const payload = JSON.stringify(value, null, 2);
    const tmp = `${p}.tmp.${process.pid}.${Date.now()}.${Math.random().toString(16).slice(2, 8)}`;
    try {
      fs.writeFileSync(tmp, payload, 'utf-8');
      fs.renameSync(tmp, p);
    } catch {
      try {
        if (fs.existsSync(tmp)) fs.unlinkSync(tmp);
      } catch {}
      fs.writeFileSync(p, payload, 'utf-8');
    }
    return true;
  };

  return {
    get: (key, defaultVal = null) => readJson(key, defaultVal),
    set: (key, value) => writeJson(key, value),
    delete: (key) => {
      const p = resolveKeyPath(key);
      if (!fs.existsSync(p)) return false;
      fs.unlinkSync(p);
      return true;
    },
    list: () => {
      if (!fs.existsSync(pluginRoot)) return [];
      return fs
        .readdirSync(pluginRoot)
        .filter((f) => f.endsWith('.json'))
        .map((f) => f.slice(0, -5));
    },
    readJson,
    writeJson,
  };
}

/**
 * 执行 DSH waterfall / 普通异步监听链：
 * - 双参/多参回调 `fn(payload, next)`：支持调用 `next()` 继续、或直接返回 `{ block: true, ... }` 短路；
 * - 单参回调 `fn(payload)`：直接合并返回对象并向后传递，若 `block: true` 则短路。
 */
export async function runWaterfall(listeners, initialPayload = {}) {
  const list = Array.isArray(listeners) ? listeners : [];
  let state = { ...(initialPayload || {}) };

  async function dispatch(idx, cur) {
    if (idx >= list.length) return cur;
    const fn = list[idx];
    let nextCalled = false;
    let downstream = cur;

    const next = async (override) => {
      nextCalled = true;
      const merged =
        override && typeof override === 'object' ? { ...cur, ...override } : cur;
      downstream = await dispatch(idx + 1, merged);
      return downstream;
    };

    const res = fn.length >= 2 ? await fn(cur, next) : await fn(cur);
    if (nextCalled) {
      if (res && typeof res === 'object' && res !== downstream) {
        return { ...downstream, ...res };
      }
      return downstream;
    }

    const updated = res && typeof res === 'object' ? { ...cur, ...res } : cur;
    if (updated.block) {
      return updated;
    }
    // 2+ 参数回调若显式 return 了非 undefined 的对象且没调 next()，视作有意接管短路
    if (fn.length >= 2 && res !== undefined) {
      return updated;
    }
    return dispatch(idx + 1, updated);
  }

  state = await dispatch(0, state);
  return state;
}

/**
 * 创建面向单个插件实例（Scoped to agentScope + pluginKey）的 DSH Cordis 兼容 Host Context。
 */
export function createHostContext({
  agentScope = 'default',
  pluginKey = 'plugin',
  entryId = '',
  storageDir = '/srv/data/artifacts/plugin-storage',
  sharedServices = null,
  sharedEmitter = null,
} = {}) {
  const disposers = [];
  const services = new Map();
  const sections = [];
  const tools = [];
  const restrictions = [];
  const guards = [];
  const listeners = new Map();
  const inactiveReasons = [];
  const asyncTasks = [];

  const storage = createScopedStorage(storageDir, agentScope, pluginKey);
  services.set('storage', storage);
  services.set('storage-domain', storage);
  services.set('storageDomain', storage);

  const localeApi = sharedServices?.locale || {
    resolveText(val, lang = 'zh') {
      if (typeof val === 'string') return val;
      if (val && typeof val === 'object') {
        return val[lang] ?? val['zh-CN'] ?? val.zh ?? val.en ?? Object.values(val)[0];
      }
      return undefined;
    },
  };
  services.set('locale', localeApi);

  const makeLogger = (scopeName) => {
    const prefix = `[plugin:${scopeName || pluginKey}]`;
    return {
      info: (...a) => console.log(prefix, ...a),
      warn: (...a) => console.warn(prefix, ...a),
      error: (...a) => console.error(prefix, ...a),
      debug: (...a) => console.debug(prefix, ...a),
    };
  };
  const loggerFn = Object.assign((scopeName) => makeLogger(scopeName), makeLogger(pluginKey));

  const systemPrompt = {
    section({ name, order = 5000, text }) {
      const entry = {
        name: String(name || `${pluginKey}:section`),
        order: Number.isFinite(Number(order)) ? Number(order) : 5000,
        text,
      };
      sections.push(entry);
      const dispose = () => {
        const idx = sections.indexOf(entry);
        if (idx >= 0) sections.splice(idx, 1);
      };
      disposers.push(dispose);
      return dispose;
    },
    async assemble(rtCtx = {}) {
      const ordered = [...sections].sort((a, b) => a.order - b.order);
      const out = [];
      for (const s of ordered) {
        const val = typeof s.text === 'function' ? await s.text(rtCtx) : s.text;
        const str = val == null ? '' : String(val).trim();
        if (str) {
          out.push({ name: s.name, order: s.order, text: str });
        }
      }
      return out;
    },
  };
  services.set('system-prompt', systemPrompt);
  services.set('systemPrompt', systemPrompt);

  const toolsApi = {
    register(toolDef) {
      if (!toolDef || !toolDef.name) {
        throw new Error('ctx.tools.register requires toolDef.name');
      }
      const norm = {
        name: String(toolDef.name),
        description: String(toolDef.description || ''),
        parameters: toolDef.parameters || toolDef.inputSchema || { type: 'object', properties: {} },
        execute: toolDef.execute || toolDef.handler,
        pluginKey,
      };
      tools.push(norm);
      const sharedUnreg = sharedServices?.tools?.register ? sharedServices.tools.register(norm) : null;
      const dispose = () => {
        const idx = tools.indexOf(norm);
        if (idx >= 0) tools.splice(idx, 1);
        if (typeof sharedUnreg === 'function') sharedUnreg();
      };
      disposers.push(dispose);
      return dispose;
    },
    defineTool(def) {
      return def;
    },
    restrict(rule) {
      restrictions.push(rule);
      const dispose = () => {
        const idx = restrictions.indexOf(rule);
        if (idx >= 0) restrictions.splice(idx, 1);
      };
      disposers.push(dispose);
      return dispose;
    },
    guard(fn) {
      if (typeof fn !== 'function') return () => {};
      guards.push(fn);
      const dispose = () => {
        const idx = guards.indexOf(fn);
        if (idx >= 0) guards.splice(idx, 1);
      };
      disposers.push(dispose);
      return dispose;
    },
  };
  services.set('tools', toolsApi);

  const bindScopedService = (serviceKey, targetApi) => {
    if (!targetApi) return undefined;
    services.set(serviceKey, targetApi);
    return targetApi;
  };

  if (sharedServices) {
    if (sharedServices.llm) {
      const scopedLlm = {
        ...sharedServices.llm,
        registerAdapter: (providers, adapter) => {
          const handle = sharedServices.llm.registerAdapter(providers, adapter, pluginKey);
          disposers.push(handle);
          return handle;
        },
        registerConfigurableProviders: (entries) => {
          const handle = sharedServices.llm.registerConfigurableProviders(entries, pluginKey);
          disposers.push(handle);
          return handle;
        },
        registerModelDiscovery: (ns, fn) => {
          const handle = sharedServices.llm.registerModelDiscovery(ns, fn, pluginKey);
          disposers.push(handle);
          return handle;
        },
      };
      bindScopedService('llm', scopedLlm);
    }
    if (sharedServices.settings) {
      const scopedSettings = {
        ...sharedServices.settings,
        configure: (policy, fiber) => {
          const d = sharedServices.settings.configure(policy, fiber || ctx.fiber);
          disposers.push(d);
          return d;
        },
      };
      bindScopedService('settings', scopedSettings);
    }
    if (sharedServices.webServer) {
      const scopedWebServer = {
        ...sharedServices.webServer,
        register: (route) => {
          const d = sharedServices.webServer.register(route, pluginKey);
          disposers.push(d);
          return d;
        },
      };
      bindScopedService('webServer', scopedWebServer);
      bindScopedService('web-server', scopedWebServer);
    }
    if (sharedServices.web) {
      const scopedWeb = {
        ...sharedServices.web,
        registerSearchProvider: (provider) => {
          const d = sharedServices.web.registerSearchProvider(provider, pluginKey);
          disposers.push(d);
          return d;
        },
        registerFetchProvider: (provider) => {
          const d = sharedServices.web.registerFetchProvider(provider, pluginKey);
          disposers.push(d);
          return d;
        },
      };
      bindScopedService('web', scopedWeb);
    }
    if (sharedServices.commands) {
      const scopedCommands = {
        ...sharedServices.commands,
        register: (definition) => {
          const d = sharedServices.commands.register(definition, pluginKey);
          disposers.push(d);
          return d;
        },
      };
      bindScopedService('commands', scopedCommands);
    }
  }

  const effectiveNs = entryId || pluginKey;
  const ctx = {
    agentScope,
    pluginKey,
    fiber: {
      uid: pluginKey,
      entry: { options: { id: effectiveNs, name: pluginKey } },
    },
    locale: localeApi,
    systemPrompt,
    tools: toolsApi,
    storage,
    storageDomain: storage,
    ...(services.has('llm') ? { llm: services.get('llm') } : {}),
    ...(services.has('settings') ? { settings: services.get('settings') } : {}),
    ...(services.has('webServer') ? { webServer: services.get('webServer') } : {}),
    ...(services.has('web') ? { web: services.get('web') } : {}),
    ...(services.has('commands') ? { commands: services.get('commands') } : {}),
    effect(fn) {
      if (typeof fn !== 'function') return () => {};
      const cleanup = fn(ctx);
      if (cleanup && typeof cleanup.then === 'function') {
        const tracked = cleanup.then((resolved) => {
          if (typeof resolved === 'function') disposers.push(resolved);
        });
        asyncTasks.push(tracked);
        return () => {};
      }
      if (typeof cleanup === 'function') {
        disposers.push(cleanup);
        return cleanup;
      }
      return () => {};
    },
    inject(deps, cb) {
      if (typeof cb !== 'function') return () => {};
      const reqs = normalizeInjectSpec(deps);
      const missing = reqs.filter((d) => !SUPPORTED_SERVICES.has(d) && !services.has(d));
      if (missing.length) {
        inactiveReasons.push(`Missing optional services: ${missing.join(', ')}`);
        return () => {};
      }
      // Defer inject callbacks via microtask so synchronous declarations inside apply() finish first (avoiding TDZ)
      let disposed = false;
      let innerCleanup = null;
      const p = Promise.resolve()
        .then(() => {
          if (disposed) return null;
          return ctx.effect(() => cb(ctx));
        })
        .then((fn) => {
          if (typeof fn === 'function') innerCleanup = fn;
        });
      asyncTasks.push(p);
      const cancel = () => {
        disposed = true;
        if (typeof innerCleanup === 'function') {
          const ret = innerCleanup();
          if (ret && typeof ret.then === 'function') ret.catch(() => {});
        }
      };
      disposers.push(cancel);
      return cancel;
    },
    set(name, val) {
      services.set(name, val);
    },
    get(name) {
      return services.get(name);
    },
    remove(name) {
      return services.delete(name);
    },
    on(eventName, listener) {
      if (!eventName || typeof listener !== 'function') return () => {};
      const key = String(eventName);
      if (!listeners.has(key)) listeners.set(key, []);
      const arr = listeners.get(key);
      arr.push(listener);
      const sharedOff = sharedEmitter ? sharedEmitter.on(key, listener) : null;
      const dispose = () => {
        const idx = arr.indexOf(listener);
        if (idx >= 0) arr.splice(idx, 1);
        if (typeof sharedOff === 'function') sharedOff();
      };
      disposers.push(dispose);
      return dispose;
    },
    emit(eventName, ...args) {
      const key = String(eventName || '');
      if (!key) return;
      if (sharedEmitter) sharedEmitter.emit(key, ...args);
      const arr = listeners.get(key);
      if (arr) {
        for (const fn of [...arr]) {
          try {
            fn(...args);
          } catch (err) {
            console.error(`[plugin:${pluginKey}] listener ${key} error:`, err);
          }
        }
      }
    },
    logger: loggerFn,
  };

  async function waitReady() {
    while (asyncTasks.length) {
      await Promise.all(asyncTasks.splice(0));
    }
  }

  function dispose() {
    while (disposers.length) {
      const fn = disposers.pop();
      try {
        if (typeof fn === 'function') {
          const ret = fn();
          if (ret && typeof ret.then === 'function') {
            ret.catch((err) => console.error(`[plugin:${pluginKey}] async dispose error:`, err));
          }
        }
      } catch (err) {
        console.error(`[plugin:${pluginKey}] dispose error:`, err);
      }
    }
    sections.length = 0;
    tools.length = 0;
    restrictions.length = 0;
    guards.length = 0;
    listeners.clear();
  }

  function getRestrictedToolNames(candidateTools = []) {
    const out = new Set();
    for (const rule of restrictions) {
      if (typeof rule === 'string') {
        out.add(rule);
      } else if (Array.isArray(rule)) {
        for (const t of rule) out.add(String(t));
      } else if (typeof rule === 'function') {
        for (const t of candidateTools) {
          try {
            if (rule(t)) out.add(String(t));
          } catch {}
        }
      }
    }
    return [...out];
  }

  function runGuards(callCtx) {
    for (const fn of guards) {
      const res = fn(callCtx);
      if (res === false) {
        return { block: true, block_message: '工具调用被插件 guard 拒绝' };
      }
      if (typeof res === 'string' && res.trim()) {
        return { block: true, block_message: res.trim() };
      }
      if (res && typeof res === 'object' && (res.block || res.deny || res.allowed === false)) {
        return {
          block: true,
          block_message: String(res.block_message || res.reason || res.message || '工具调用被插件 guard 拒绝'),
        };
      }
    }
    return { block: false };
  }

  return {
    ctx,
    pluginKey,
    agentScope,
    systemPrompt,
    sections,
    tools,
    restrictions,
    guards,
    listeners,
    inactiveReasons,
    waitReady,
    dispose,
    getRestrictedToolNames,
    runGuards,
  };
}
