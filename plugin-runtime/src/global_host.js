import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { createHostContext } from './cordis_kernel.js';
import { inspectBundleDir, loadPluginModule } from './bundle_loader.js';

function safeSegment(raw, fallback = 'default') {
  const s = String(raw || '').replace(/[^a-zA-Z0-9._-]/g, '_').slice(0, 120);
  return s && s !== '.' && s !== '..' ? s : fallback;
}

function hashJson(obj) {
  return crypto.createHash('sha1').update(JSON.stringify(obj ?? null)).digest('hex').slice(0, 16);
}

function createVolatileRef(getter, setter) {
  return {
    get: getter,
    set: setter,
    [Symbol.for('dsh.volatile')]: true,
    toJSON: getter,
  };
}

function clonePlain(obj) {
  if (obj === null || typeof obj !== 'object') return obj;
  if (typeof obj.get === 'function' && obj[Symbol.for('dsh.volatile')]) {
    return clonePlain(obj.get());
  }
  if (Array.isArray(obj)) return obj.map(clonePlain);
  const out = {};
  for (const [k, v] of Object.entries(obj)) {
    out[k] = clonePlain(v);
  }
  return out;
}

function setAtPath(root, pathArr, value) {
  if (!pathArr.length) {
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      return { ...value };
    }
    return value;
  }
  const cloned = root && typeof root === 'object' && !Array.isArray(root) ? { ...root } : {};
  let cur = cloned;
  for (let i = 0; i < pathArr.length - 1; i++) {
    const seg = String(pathArr[i]);
    const next = cur[seg];
    cur[seg] = next && typeof next === 'object' && !Array.isArray(next) ? { ...next } : {};
    cur = cur[seg];
  }
  cur[String(pathArr[pathArr.length - 1])] = clonePlain(value);
  return cloned;
}

function unsetAtPath(root, pathArr) {
  if (!pathArr.length || !root || typeof root !== 'object') return root;
  const cloned = Array.isArray(root) ? [...root] : { ...root };
  let cur = cloned;
  for (let i = 0; i < pathArr.length - 1; i++) {
    const seg = String(pathArr[i]);
    const next = cur[seg];
    if (!next || typeof next !== 'object') return cloned;
    cur[seg] = Array.isArray(next) ? [...next] : { ...next };
    cur = cur[seg];
  }
  const last = pathArr[pathArr.length - 1];
  if (Array.isArray(cur)) {
    const idx = Number(last);
    if (Number.isInteger(idx) && idx >= 0 && idx < cur.length) {
      cur.splice(idx, 1);
    }
  } else {
    delete cur[String(last)];
  }
  return cloned;
}

function convertOpenAiMessagesToDsh(messages = []) {
  const sysParts = [];
  const out = [];
  for (const m of Array.isArray(messages) ? messages : []) {
    if (!m || !m.role) continue;
    if (m.role === 'system') {
      const txt = typeof m.content === 'string'
        ? m.content
        : (Array.isArray(m.content) ? m.content.filter((b) => b?.type === 'text').map((b) => b.text || '').join('\n') : '');
      if (txt.trim()) sysParts.push(txt);
      continue;
    }
    if (m.role === 'user') {
      if (typeof m.content === 'string') {
        out.push({ role: 'user', content: [{ type: 'text', text: m.content }] });
      } else if (Array.isArray(m.content)) {
        const blocks = m.content.map((b) => {
          if (typeof b === 'string') return { type: 'text', text: b };
          if (b?.type === 'image_url') {
            return { type: 'text', text: `[image: ${b?.image_url?.url ? 'attached' : ''}]` };
          }
          if (b?.type === 'text') return { type: 'text', text: b.text || '' };
          return b;
        });
        out.push({ role: 'user', content: blocks });
      }
      continue;
    }
    if (m.role === 'assistant') {
      const blocks = [];
      if (typeof m.content === 'string' && m.content) {
        blocks.push({ type: 'text', text: m.content });
      } else if (Array.isArray(m.content)) {
        for (const b of m.content) blocks.push(b);
      }
      if (Array.isArray(m.tool_calls)) {
        for (const tc of m.tool_calls) {
          let args = tc?.function?.arguments || {};
          if (typeof args === 'string') {
            try { args = JSON.parse(args); } catch { args = {}; }
          }
          blocks.push({
            type: 'tool-call',
            id: tc.id || `call_${crypto.randomBytes(4).toString('hex')}`,
            name: tc?.function?.name || '',
            arguments: args,
          });
        }
      }
      if (!blocks.length) blocks.push({ type: 'text', text: '' });
      out.push({ role: 'assistant', content: blocks });
      continue;
    }
    if (m.role === 'tool') {
      const text = typeof m.content === 'string'
        ? m.content
        : (Array.isArray(m.content) ? m.content.map((b) => b?.text || '').join('\n') : String(m.content || ''));
      out.push({
        role: 'tool',
        toolCallId: m.tool_call_id || m.toolCallId || '',
        content: [{ type: 'text', text }],
      });
    }
  }
  return {
    system: sysParts.join('\n\n') || undefined,
    messages: out,
  };
}

export class GlobalDshHost {
  constructor({ pluginsDir, storageDir }) {
    this.pluginsDir = path.resolve(pluginsDir);
    this.storageDir = path.resolve(storageDir);
    this.settingsDir = path.join(this.storageDir, '__settings__');
    fs.mkdirSync(this.settingsDir, { recursive: true });

    this.mountedPlugins = new Map(); // pluginKey -> { fingerprint, host, desc, status, error, inject }
    this.reconciledOnce = false;
    this.reconcilePromise = null;

    this.adapterRegs = [];
    this.configurableRegs = [];
    this.discoveryHandlers = new Map(); // settingsNs -> { fn, pluginKey }
    this.adapterWaiters = new Map(); // pluginKey -> Set<resolve>

    this.settingsMap = new Map(); // ns -> { ns, revision, autoGenerate, plain, schema, pluginKey }
    this.webRoutes = []; // { kind, path, handler, pluginKey }
    this.searchProviders = new Map(); // id -> { provider, pluginKey }
    this.fetchProviders = new Map(); // id -> { provider, pluginKey }
    this.commands = new Map(); // name -> { name, description, input, handler, pluginKey }
    this.globalTools = new Map(); // name -> toolDef

    this.emitterListeners = new Map();
    this.emitter = {
      on: (ev, fn) => {
        const k = String(ev);
        if (!this.emitterListeners.has(k)) this.emitterListeners.set(k, new Set());
        this.emitterListeners.get(k).add(fn);
        return () => this.emitterListeners.get(k)?.delete(fn);
      },
      emit: (ev, ...args) => {
        const set = this.emitterListeners.get(String(ev));
        if (!set) return;
        for (const fn of [...set]) {
          try {
            fn(...args);
          } catch (err) {
            console.error(`[global-host] event listener ${ev} error:`, err);
          }
        }
      },
    };

    this.localeApi = {
      resolveText(val, lang = 'zh') {
        if (typeof val === 'string') return val;
        if (val && typeof val === 'object') {
          return val[lang] ?? val['zh-CN'] ?? val.zh ?? val.en ?? Object.values(val)[0];
        }
        return undefined;
      },
    };

    this.sharedServices = this._buildSharedServices();
  }

  _buildSharedServices() {
    const self = this;

    const llm = {
      registerAdapter(providers, adapter, pluginKey = 'unknown') {
        const list = Array.isArray(providers) ? providers.map(String).filter(Boolean) : [];
        if (!list.length) {
          const err = new Error('an adapter must register at least one provider');
          err.code = 'INVALID_ADAPTER';
          throw err;
        }
        const rec = { providers: list, adapter, pluginKey, active: true };
        self.adapterRegs.push(rec);
        self._notifyAdapterWaiter(pluginKey);
        self.emitter.emit('llm/adapters-updated');

        const dispose = () => {
          rec.active = false;
          rec.providers = [];
          const idx = self.adapterRegs.indexOf(rec);
          if (idx >= 0) self.adapterRegs.splice(idx, 1);
          self.emitter.emit('llm/adapters-updated');
        };
        dispose.replace = (nextProviders) => {
          rec.providers = Array.isArray(nextProviders) ? nextProviders.map(String).filter(Boolean) : [];
          self.emitter.emit('llm/adapters-updated');
        };
        return dispose;
      },

      registerConfigurableProviders(entries, pluginKey = 'unknown') {
        const rec = {
          entries: Array.isArray(entries) ? [...entries] : [],
          pluginKey,
        };
        self.configurableRegs.push(rec);
        const dispose = () => {
          rec.entries = [];
          const idx = self.configurableRegs.indexOf(rec);
          if (idx >= 0) self.configurableRegs.splice(idx, 1);
        };
        dispose.replace = (nextEntries) => {
          rec.entries = Array.isArray(nextEntries) ? [...nextEntries] : [];
        };
        return dispose;
      },

      registerModelDiscovery(ns, fn, pluginKey = 'unknown') {
        const key = String(ns || pluginKey);
        const rec = { fn, pluginKey };
        self.discoveryHandlers.set(key, rec);
        return () => {
          if (self.discoveryHandlers.get(key) === rec) {
            self.discoveryHandlers.delete(key);
          }
        };
      },

      listProviders() {
        const seen = [];
        for (const reg of self.adapterRegs) {
          if (!reg.active) continue;
          for (const p of reg.providers) {
            if (!seen.includes(p)) seen.push(p);
          }
        }
        return seen;
      },

      async listModels(provider) {
        const prov = String(provider || '').trim();
        const reg = self.adapterRegs.find((r) => r.active && r.providers.includes(prov));
        if (!reg) return [];
        return reg.adapter.listModels(prov);
      },

      async resolveModelInfo(provider, model, signal) {
        const prov = String(provider || '').trim();
        const reg = self.adapterRegs.find((r) => r.active && r.providers.includes(prov));
        if (!reg) {
          throw new Error(`No LLM adapter registered for provider "${prov}"`);
        }
        return reg.adapter.resolveModel(prov, model, signal);
      },

      async prepareCall(config, signal) {
        const prov = String(config?.provider || '').trim();
        const reg = self.adapterRegs.find((r) => r.active && r.providers.includes(prov));
        if (!reg) {
          throw new Error(`No LLM adapter registered for provider "${prov}"`);
        }
        const prepared = await reg.adapter.prepareCall(prov, config.model, signal);
        return {
          model: prepared.model,
          dispatch: (options) => prepared.stream(options),
        };
      },

      async *stream(options) {
        const prov = String(options?.provider || '').trim();
        const reg = self.adapterRegs.find((r) => r.active && r.providers.includes(prov));
        if (!reg) {
          throw new Error(`No LLM adapter registered for provider "${prov}"`);
        }
        const prepared = await reg.adapter.prepareCall(prov, options.model, options.signal);
        yield* prepared.stream(options);
      },
    };

    const settings = {
      configure(policy = {}, fiber = null) {
        const ns = fiber?.entry?.options?.id;
        if (ns && self.settingsMap.has(ns) && typeof policy?.auto === 'boolean') {
          self.settingsMap.get(ns).autoGenerate = policy.auto;
        }
        return () => {};
      },
      describe() {
        const rows = [];
        for (const rec of self.settingsMap.values()) {
          const snapshot = clonePlain(rec.plain);
          rows.push({
            ns: rec.ns,
            revision: rec.revision,
            autoGenerate: rec.autoGenerate,
            value: snapshot,
            user: snapshot,
            base: snapshot,
          });
        }
        return rows;
      },
      async mutate(ns, ops = [], expectedRevision) {
        const rec = self.settingsMap.get(String(ns));
        if (!rec) throw new Error(`Unknown settings namespace "${ns}"`);
        if (expectedRevision !== undefined && expectedRevision !== rec.revision) {
          const err = new Error(`Settings revision mismatch for ${ns}`);
          err.code = 'SETTINGS_CONFLICT';
          throw err;
        }
        let next = clonePlain(rec.plain);
        for (const op of Array.isArray(ops) ? ops : []) {
          if (!op) continue;
          const p = Array.isArray(op.path) ? op.path : [];
          if (op.op === 'set') next = setAtPath(next, p, op.value);
          else if (op.op === 'unset') next = unsetAtPath(next, p);
        }
        rec.plain = next;
        rec.revision += 1;
        self._saveSettingsFile(rec.ns, rec.plain);
        self.emitter.emit('loader/volatile-update', { ns: rec.ns });
        return { ns: rec.ns, revision: rec.revision };
      },
      async update(ns, patch = {}) {
        const rec = self.settingsMap.get(String(ns));
        if (!rec) throw new Error(`Unknown settings namespace "${ns}"`);
        rec.plain = { ...rec.plain, ...clonePlain(patch) };
        rec.revision += 1;
        self._saveSettingsFile(rec.ns, rec.plain);
        self.emitter.emit('loader/volatile-update', { ns: rec.ns });
        return { ns: rec.ns, revision: rec.revision };
      },
      get(key, fallback) {
        return self.settingsMap.get(String(key))?.plain ?? fallback;
      },
      set(key, val) {
        const ns = String(key);
        const rec = self.settingsMap.get(ns);
        if (rec) {
          rec.plain = clonePlain(val);
          rec.revision += 1;
          self._saveSettingsFile(ns, rec.plain);
          self.emitter.emit('loader/volatile-update', { ns });
        }
        return true;
      },
    };

    const webServer = {
      protocol: 'http:',
      port: Number(process.env.PORT || 8095),
      getOrigin() {
        return `http://127.0.0.1:${this.port}`;
      },
      register(route, pluginKey = 'unknown') {
        if (!route || !route.path || typeof route.handler !== 'function') {
          throw new Error('webServer.register requires { path, handler }');
        }
        const rec = {
          kind: route.kind === 'prefix' ? 'prefix' : 'exact',
          path: String(route.path),
          handler: route.handler,
          pluginKey,
        };
        self.webRoutes.push(rec);
        return () => {
          const idx = self.webRoutes.indexOf(rec);
          if (idx >= 0) self.webRoutes.splice(idx, 1);
        };
      },
      registerUpgrade() {
        return () => {};
      },
    };

    const web = {
      registerSearchProvider(provider, pluginKey = 'unknown') {
        if (!provider?.id || typeof provider.search !== 'function') {
          throw new Error('web.registerSearchProvider requires { id, search }');
        }
        const id = String(provider.id);
        const rec = { provider, pluginKey };
        self.searchProviders.set(id, rec);
        return () => {
          if (self.searchProviders.get(id) === rec) self.searchProviders.delete(id);
        };
      },
      registerFetchProvider(provider, pluginKey = 'unknown') {
        if (!provider?.id || typeof provider.fetch !== 'function') {
          throw new Error('web.registerFetchProvider requires { id, fetch }');
        }
        const id = String(provider.id);
        const rec = { provider, pluginKey };
        self.fetchProviders.set(id, rec);
        return () => {
          if (self.fetchProviders.get(id) === rec) self.fetchProviders.delete(id);
        };
      },
      async search(request, signal) {
        const entries = [...self.searchProviders.values()];
        const usable = entries.filter((e) => (typeof e.provider.available === 'function' ? e.provider.available() : true));
        const chosen = usable[0] || entries[0];
        if (!chosen) {
          const err = new Error('No web search provider available');
          err.code = 'WEB_PROVIDER_UNAVAILABLE';
          throw err;
        }
        const maxResults = Number(request?.maxResults) > 0 ? Number(request.maxResults) : 8;
        const result = await chosen.provider.search({ ...request, maxResults }, signal);
        const sources = Array.isArray(result?.sources) ? result.sources.slice(0, maxResults) : [];
        return {
          ...result,
          sources,
          truncated: Boolean(result?.truncated || (Array.isArray(result?.sources) && result.sources.length > maxResults)),
          provider_id: chosen.provider.id,
        };
      },
      async fetch(request, signal) {
        const entries = [...self.fetchProviders.values()];
        const chosen = entries[0];
        if (!chosen) {
          const err = new Error('No web fetch provider available');
          err.code = 'WEB_PROVIDER_UNAVAILABLE';
          throw err;
        }
        return chosen.provider.fetch(request, signal);
      },
    };

    const commands = {
      register(definition, pluginKey = 'unknown') {
        const rawName = String(definition?.name || '').trim().toLowerCase().replace(/^\/+/, '');
        if (!rawName || typeof definition?.handler !== 'function') {
          throw new Error('commands.register requires { name, handler }');
        }
        const rec = {
          name: rawName,
          description: String(definition.description || ''),
          input: definition.input || null,
          handler: definition.handler,
          pluginKey,
        };
        self.commands.set(rawName, rec);
        return () => {
          if (self.commands.get(rawName) === rec) self.commands.delete(rawName);
        };
      },
      registerFileReceiptResolver() {
        return () => {};
      },
    };

    const tools = {
      register(toolDef) {
        if (!toolDef?.name) return () => {};
        self.globalTools.set(toolDef.name, toolDef);
        return () => {
          if (self.globalTools.get(toolDef.name) === toolDef) self.globalTools.delete(toolDef.name);
        };
      },
    };

    return {
      locale: this.localeApi,
      llm,
      settings,
      webServer,
      web,
      commands,
      tools,
    };
  }

  _notifyAdapterWaiter(pluginKey) {
    const set = this.adapterWaiters.get(pluginKey);
    if (!set) return;
    for (const resolve of [...set]) {
      set.delete(resolve);
      resolve();
    }
  }

  _waitForAdapter(pluginKey, timeoutMs = 2500) {
    const alreadyRegistered = this.adapterRegs.some((r) => r.pluginKey === pluginKey);
    if (alreadyRegistered) {
      return new Promise((r) => setTimeout(r, 250));
    }
    return new Promise((resolve) => {
      if (!this.adapterWaiters.has(pluginKey)) {
        this.adapterWaiters.set(pluginKey, new Set());
      }
      const set = this.adapterWaiters.get(pluginKey);
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        set.delete(onSignal);
        resolve();
      };
      const onSignal = () => {
        // Give catalog warm-up a brief grace window after adapter attaches
        setTimeout(finish, 400);
      };
      const timer = setTimeout(finish, timeoutMs);
      set.add(onSignal);
    });
  }

  _settingsFilePath(ns) {
    return path.join(this.settingsDir, `${safeSegment(ns, 'settings')}.json`);
  }

  _loadSettingsFile(ns, fallback = {}) {
    const fp = this._settingsFilePath(ns);
    if (!fs.existsSync(fp)) return clonePlain(fallback);
    try {
      const parsed = JSON.parse(fs.readFileSync(fp, 'utf-8'));
      if (parsed && typeof parsed === 'object') {
        return { ...clonePlain(fallback), ...parsed };
      }
    } catch {}
    return clonePlain(fallback);
  }

  _saveSettingsFile(ns, plain) {
    try {
      fs.mkdirSync(this.settingsDir, { recursive: true });
      const fp = this._settingsFilePath(ns);
      fs.writeFileSync(fp, JSON.stringify(plain, null, 2), 'utf-8');
    } catch (err) {
      console.warn(`[global-host] failed to save settings for ${ns}:`, err?.message || err);
    }
  }

  _buildPluginConfig(ns, desc, mod, pluginKey) {
    const baseRaw = { ...(desc.default_config || {}) };
    const loadedPlain = this._loadSettingsFile(ns, baseRaw);
    const schema = mod?.Config;
    let normalizedPlain = loadedPlain;
    if (typeof schema === 'function') {
      try {
        normalizedPlain = schema(loadedPlain);
      } catch (err) {
        console.warn(`[global-host] schema validation warning for ${pluginKey}:`, err?.message || err);
      }
    }
    const rec = {
      ns,
      revision: (this.settingsMap.get(ns)?.revision || 0) + 1,
      autoGenerate: true,
      plain: normalizedPlain && typeof normalizedPlain === 'object' ? normalizedPlain : {},
      schema,
      pluginKey,
    };
    this.settingsMap.set(ns, rec);

    const liveConfig = { ...rec.plain };
    const dict = schema?.dict;
    if (dict && typeof dict === 'object') {
      for (const [k, subSchema] of Object.entries(dict)) {
        if (subSchema?.meta?.volatile) {
          liveConfig[k] = createVolatileRef(
            () => rec.plain[k],
            (v) => { rec.plain[k] = v; },
          );
        }
      }
    }
    return liveConfig;
  }

  async ensureReconciled() {
    if (this.reconciledOnce) return;
    await this.reconcile();
  }

  async reconcile({ force = false, targetKey = '' } = {}) {
    if (this.reconcilePromise) {
      await this.reconcilePromise;
      if (!force && !targetKey) return;
    }
    this.reconcilePromise = this._doReconcile({ force, targetKey }).finally(() => {
      this.reconcilePromise = null;
    });
    return this.reconcilePromise;
  }

  async _doReconcile({ force = false, targetKey = '' } = {}) {
    this.globalEpoch = this.globalEpoch || 0;
    this.reloadEpochs = this.reloadEpochs || new Map();
    if (force) {
      const tk = String(targetKey || '').trim();
      if (tk) {
        this.reloadEpochs.set(tk, (this.reloadEpochs.get(tk) || 0) + 1);
      } else {
        this.globalEpoch += 1;
      }
    }
    const desired = new Map();
    if (fs.existsSync(this.pluginsDir)) {
      for (const entry of fs.readdirSync(this.pluginsDir, { withFileTypes: true })) {
        if (!entry.isDirectory() || entry.name.startsWith('.')) continue;
        const dir = path.join(this.pluginsDir, entry.name);
        try {
          const desc = inspectBundleDir(dir);
          let mtime = 0;
          let size = 0;
          if (desc.entry && fs.existsSync(desc.entry)) {
            const st = fs.statSync(desc.entry);
            mtime = Math.trunc(st.mtimeMs);
            size = st.size;
          }
          const keyEpoch = (this.globalEpoch || 0) + (this.reloadEpochs.get(desc.key) || 0);
          const fp = `${keyEpoch}:${desc.enabled}:${desc.kind}:${mtime}:${size}:${hashJson(desc.default_config)}`;
          desired.set(desc.key, { desc, fp });
        } catch {}
      }
    }

    // Dispose removed, disabled, or changed mounts
    for (const [key, mounted] of [...this.mountedPlugins.entries()]) {
      const target = desired.get(key);
      if (!target || !target.desc.enabled || target.desc.kind !== 'host' || !target.desc.entry || mounted.fp !== target.fp) {
        if (mounted.host) mounted.host.dispose();
        this.mountedPlugins.delete(key);
      }
    }

    const waitPromises = [];
    for (const [key, { desc, fp }] of desired.entries()) {
      if (!desc.enabled) {
        this.mountedPlugins.set(key, {
          fp,
          desc,
          host: null,
          inject: [],
          status: 'disabled',
          error: '',
        });
        continue;
      }
      if (desc.kind !== 'host' || !desc.entry) {
        this.mountedPlugins.set(key, {
          fp,
          desc,
          host: null,
          inject: [],
          status: 'inactive',
          error: desc.kind === 'ui-only' ? 'UI-only bundle' : `kind=${desc.kind}`,
        });
        continue;
      }
      if (this.mountedPlugins.has(key)) continue;

      const ns = desc.entry_id || key;
      const host = createHostContext({
        agentScope: '__global__',
        pluginKey: key,
        entryId: ns,
        storageDir: this.storageDir,
        sharedServices: this.sharedServices,
        sharedEmitter: this.emitter,
      });

      try {
        const { mod, inject } = await loadPluginModule(desc.entry);
        const liveConfig = this._buildPluginConfig(ns, desc, mod, key);

        if (typeof mod.apply === 'function') {
          const ret = await mod.apply(host.ctx, liveConfig);
          if (typeof ret === 'function') {
            host.ctx.effect(() => ret);
          }
        } else if (typeof mod.default === 'function') {
          try {
            // eslint-disable-next-line new-cap
            await new mod.default(host.ctx, liveConfig);
          } catch (ctorErr) {
            if (String(ctorErr?.message || '').includes('not a constructor')) {
              await mod.default(host.ctx, liveConfig);
            } else {
              throw ctorErr;
            }
          }
        } else {
          throw new Error(`Entry ${path.basename(desc.entry)} exports neither apply() nor default`);
        }

        await host.waitReady();
        this.mountedPlugins.set(key, {
          fp,
          desc,
          host,
          inject,
          status: 'active',
          error: '',
        });

        if (inject.includes('llm')) {
          waitPromises.push(this._waitForAdapter(key, 2500));
        }
      } catch (err) {
        host.dispose();
        console.error(`[global-host] mount failed for ${key}:`, err);
        this.mountedPlugins.set(key, {
          fp,
          desc,
          host: null,
          inject: [],
          status: 'error',
          error: err?.message || String(err),
        });
      }
    }

    if (waitPromises.length) {
      await Promise.all(waitPromises);
    }
    this.reconciledOnce = true;
  }

  _providerDisplayName(provider, adapter) {
    for (const reg of this.configurableRegs) {
      const hit = reg.entries.find((e) => e?.provider === provider);
      if (hit?.displayName) return String(hit.displayName);
    }
    if (typeof adapter?.providerInfo === 'function') {
      try {
        const info = adapter.providerInfo(provider);
        if (info?.name) return String(info.name);
      } catch {}
    }
    return provider;
  }

  async listAllModels() {
    await this.ensureReconciled();
    const out = [];
    const seenIds = new Set();

    for (const reg of this.adapterRegs) {
      if (!reg.active) continue;
      for (const provider of reg.providers) {
        let models = [];
        try {
          models = await reg.adapter.listModels(provider);
        } catch (err) {
          console.warn(`[global-host] listModels(${provider}) error:`, err?.message || err);
          continue;
        }
        const providerLabel = this._providerDisplayName(provider, reg.adapter);
        for (const m of Array.isArray(models) ? models : []) {
          if (!m?.id) continue;
          const fullId = `${provider}/${m.id}`;
          if (seenIds.has(fullId)) continue;
          seenIds.add(fullId);

          let resolved = null;
          try {
            resolved = await reg.adapter.resolveModel(provider, m.id);
          } catch {}

          const badgeText = m.badge?.text ? this.localeApi.resolveText(m.badge.text, 'zh') : '';
          out.push({
            id: fullId,
            raw_id: m.id,
            provider,
            provider_label: providerLabel,
            label: m.name || resolved?.name || m.id,
            badge: badgeText ? { text: badgeText, tone: m.badge?.tone || 'neutral' } : null,
            context_window: resolved?.context?.contextWindow ?? m.contextWindow ?? 0,
            max_tokens: resolved?.defaultMaxTokens ?? m.maxTokens ?? 0,
            input_modalities: resolved?.inputModalities ?? m.inputModalities ?? ['text'],
            reasoning: Boolean(resolved?.reasoning || m.reasoning),
            plugin_key: reg.pluginKey,
          });
        }
      }
    }
    return out;
  }

  async _resolveModelTarget(requestedModel) {
    await this.ensureReconciled();
    const raw = String(requestedModel || '').trim();
    const slash = raw.indexOf('/');
    if (slash > 0) {
      const prov = raw.slice(0, slash);
      const mid = raw.slice(slash + 1);
      for (const reg of this.adapterRegs) {
        if (reg.active && reg.providers.includes(prov)) {
          return { provider: prov, modelId: mid, adapter: reg.adapter, pluginKey: reg.pluginKey };
        }
      }
    }
    // Fallback: search by bare model id across active adapters
    for (const reg of this.adapterRegs) {
      if (!reg.active) continue;
      for (const prov of reg.providers) {
        try {
          const models = await reg.adapter.listModels(prov);
          if (Array.isArray(models) && models.some((m) => m?.id === raw)) {
            return { provider: prov, modelId: raw, adapter: reg.adapter, pluginKey: reg.pluginKey };
          }
        } catch {}
      }
    }
    return null;
  }

  async handleLlmChatCompletion(body, res, req) {
    const requestedModel = String(body?.model || '').trim();
    const target = await this._resolveModelTarget(requestedModel);
    if (!target) {
      const msg = JSON.stringify({ error: { message: `DSH plugin model not found: ${requestedModel}`, type: 'model_not_found' } });
      res.writeHead(404, { 'content-type': 'application/json; charset=utf-8' });
      res.end(msg);
      return;
    }

    const abortController = new AbortController();
    req.on('close', () => abortController.abort());

    const { system, messages } = convertOpenAiMessagesToDsh(body.messages || []);
    const tools = Array.isArray(body.tools)
      ? body.tools.map((t) => ({
          name: t?.function?.name || t?.name || '',
          description: t?.function?.description || t?.description || '',
          parameters: t?.function?.parameters || t?.parameters || { type: 'object', properties: {} },
        })).filter((t) => t.name)
      : undefined;

    const prepared = await target.adapter.prepareCall(target.provider, target.modelId, abortController.signal);
    const modelReasoning = prepared?.model?.reasoning;
    let reasoningEffort;
    if (body.reasoning_effort && modelReasoning?.efforts?.some((e) => e.id === body.reasoning_effort)) {
      reasoningEffort = body.reasoning_effort;
    } else if (modelReasoning?.defaultEffort) {
      reasoningEffort = modelReasoning.defaultEffort;
    } else if (modelReasoning?.efforts?.some((e) => e.id === 'off')) {
      reasoningEffort = 'off';
    }

    const genOpts = {
      provider: target.provider,
      model: target.modelId,
      ...(system ? { system } : {}),
      messages,
      ...(tools?.length ? { tools } : {}),
      ...(typeof body.temperature === 'number' ? { temperature: body.temperature } : {}),
      ...(typeof body.max_tokens === 'number' && body.max_tokens > 0 ? { maxTokens: body.max_tokens } : {}),
      ...(reasoningEffort ? { reasoningEffort } : {}),
      ...(body.session_id ? { sessionId: String(body.session_id) } : {}),
      signal: abortController.signal,
    };

    const isStream = Boolean(body.stream);
    const completionId = `chatcmpl-${crypto.randomBytes(8).toString('hex')}`;
    const created = Math.floor(Date.now() / 1000);

    if (isStream) {
      res.writeHead(200, {
        'content-type': 'text/event-stream; charset=utf-8',
        'cache-control': 'no-cache',
        connection: 'keep-alive',
      });
      const writeChunk = (delta, finishReason = null, usage = undefined) => {
        const frame = {
          id: completionId,
          object: 'chat.completion.chunk',
          created,
          model: requestedModel,
          choices: [{ index: 0, delta, finish_reason: finishReason }],
          ...(usage ? { usage } : {}),
        };
        res.write(`data: ${JSON.stringify(frame)}\n\n`);
      };

      let usageOut = { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 };
      let toolIdx = 0;
      let finishReason = 'stop';
      try {
        for await (const chunk of prepared.stream(genOpts)) {
          if (chunk.type === 'reasoning-delta' && chunk.text) {
            writeChunk({ reasoning_content: chunk.text });
          } else if (chunk.type === 'text-delta' && chunk.text) {
            writeChunk({ content: chunk.text });
          } else if (chunk.type === 'block-end' && chunk.block?.type === 'tool-call') {
            writeChunk({
              tool_calls: [{
                index: toolIdx++,
                id: chunk.block.id,
                type: 'function',
                function: { name: chunk.block.name, arguments: chunk.block.arguments || '{}' },
              }],
            });
          } else if (chunk.type === 'usage' && chunk.usage) {
            usageOut = {
              prompt_tokens: chunk.usage.inputTokens || 0,
              completion_tokens: chunk.usage.outputTokens || 0,
              total_tokens: chunk.usage.totalTokens || 0,
            };
          } else if (chunk.type === 'finish') {
            if (chunk.reason?.kind === 'error') {
              const errMsg = chunk.reason.failure?.message || 'Upstream provider error';
              res.write(`data: ${JSON.stringify({ error: { message: errMsg, code: chunk.reason.failure?.code || 'UPSTREAM_ERROR' } })}\n\n`);
              break;
            }
            if (chunk.reason?.kind === 'tool-calls') finishReason = 'tool_calls';
            else if (chunk.reason?.kind === 'max-tokens') finishReason = 'length';
            writeChunk({}, finishReason, usageOut);
          }
        }
      } catch (err) {
        res.write(`data: ${JSON.stringify({ error: { message: err?.message || String(err) } })}\n\n`);
      }
      res.write('data: [DONE]\n\n');
      res.end();
      return;
    }

    // Non-streaming JSON response
    let content = '';
    let reasoning = '';
    const toolCalls = [];
    let usageOut = { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 };
    let finishReason = 'stop';
    let failureMsg = '';

    for await (const chunk of prepared.stream(genOpts)) {
      if (chunk.type === 'reasoning-delta' && chunk.text) reasoning += chunk.text;
      else if (chunk.type === 'text-delta' && chunk.text) content += chunk.text;
      else if (chunk.type === 'block-end' && chunk.block?.type === 'tool-call') {
        toolCalls.push({
          id: chunk.block.id,
          type: 'function',
          function: { name: chunk.block.name, arguments: chunk.block.arguments || '{}' },
        });
      } else if (chunk.type === 'usage' && chunk.usage) {
        usageOut = {
          prompt_tokens: chunk.usage.inputTokens || 0,
          completion_tokens: chunk.usage.outputTokens || 0,
          total_tokens: chunk.usage.totalTokens || 0,
        };
      } else if (chunk.type === 'finish') {
        if (chunk.reason?.kind === 'error') {
          failureMsg = chunk.reason.failure?.message || 'Upstream provider error';
        } else if (chunk.reason?.kind === 'tool-calls') finishReason = 'tool_calls';
        else if (chunk.reason?.kind === 'max-tokens') finishReason = 'length';
      }
    }

    if (failureMsg && !content) {
      const errBody = JSON.stringify({ error: { message: failureMsg, type: 'upstream_error' } });
      res.writeHead(502, { 'content-type': 'application/json; charset=utf-8' });
      res.end(errBody);
      return;
    }

    const message = {
      role: 'assistant',
      content,
      ...(reasoning ? { reasoning_content: reasoning } : {}),
      ...(toolCalls.length ? { tool_calls: toolCalls } : {}),
    };
    const payload = JSON.stringify({
      id: completionId,
      object: 'chat.completion',
      created,
      model: requestedModel,
      choices: [{ index: 0, message, finish_reason: finishReason }],
      usage: usageOut,
    });
    res.writeHead(200, { 'content-type': 'application/json; charset=utf-8' });
    res.end(payload);
  }

  matchWebRoute(pathname) {
    const clean = pathname === '/' ? '/' : pathname.replace(/\/+$/, '') || '/';
    for (const r of this.webRoutes) {
      if (r.kind === 'exact' && (r.path === pathname || r.path === clean)) return r;
    }
    let best = null;
    for (const r of this.webRoutes) {
      if (r.kind !== 'prefix') continue;
      const p = r.path.endsWith('/') ? r.path : `${r.path}/`;
      if (pathname === r.path || pathname.startsWith(p)) {
        if (!best || r.path.length > best.path.length) best = r;
      }
    }
    return best;
  }

  async dispatchWebRequest(req, res, targetUrlPath) {
    await this.ensureReconciled();
    const u = new URL(targetUrlPath, 'http://127.0.0.1:8095');
    const route = this.matchWebRoute(u.pathname);
    if (!route) {
      res.writeHead(404, { 'content-type': 'application/json; charset=utf-8' });
      res.end(JSON.stringify({ error: `No DSH plugin web route registered for ${u.pathname}` }));
      return;
    }
    req.url = `${u.pathname}${u.search}`;
    req.headers.host = `127.0.0.1:${this.sharedServices.webServer.port}`;
    if (req.headers.origin) {
      req.headers.origin = `http://127.0.0.1:${this.sharedServices.webServer.port}`;
    }
    await route.handler(req, res);
  }

  async listCommands() {
    await this.ensureReconciled();
    return [...this.commands.values()].map((c) => ({
      name: c.name,
      description: c.description,
      input: c.input,
      plugin_key: c.pluginKey,
    }));
  }

  async executeCommand(name, rawInput = '', sessionCtx = {}) {
    await this.ensureReconciled();
    const key = String(name || '').trim().toLowerCase().replace(/^\/+/, '');
    const rec = this.commands.get(key);
    if (!rec) {
      return { ok: false, kind: 'error', text: `未找到命令 /${key}` };
    }
    const result = await rec.handler({
      rawInput: String(rawInput || ''),
      agent: sessionCtx.agent || null,
      sessionId: sessionCtx.session_id || '',
    });
    if (typeof result === 'string') {
      return { ok: true, kind: 'success', text: result, plugin_key: rec.pluginKey };
    }
    return {
      ok: result?.kind !== 'error',
      kind: result?.kind || 'success',
      text: String(result?.text ?? JSON.stringify(result ?? '')),
      plugin_key: rec.pluginKey,
    };
  }

  async getCapabilitiesSummary() {
    await this.ensureReconciled();
    const models = await this.listAllModels();
    const modelsByPlugin = new Map();
    for (const m of models) {
      if (!modelsByPlugin.has(m.plugin_key)) modelsByPlugin.set(m.plugin_key, []);
      modelsByPlugin.get(m.plugin_key).push(m);
    }

    const pluginStates = {};
    for (const [key, m] of this.mountedPlugins.entries()) {
      const pModels = modelsByPlugin.get(key) || [];
      const pRoutes = this.webRoutes.filter((r) => r.pluginKey === key).map((r) => ({ kind: r.kind, path: r.path }));
      const pSearch = [...this.searchProviders.values()]
        .filter((s) => s.pluginKey === key)
        .map((s) => ({
          id: s.provider.id,
          title: s.provider.title || s.provider.id,
          available: typeof s.provider.available === 'function' ? Boolean(s.provider.available()) : true,
        }));
      const pCommands = [...this.commands.values()]
        .filter((c) => c.pluginKey === key)
        .map((c) => ({ name: c.name, description: c.description, input: c.input }));
      const pTools = (m.host?.tools || []).map((t) => t.name);
      const pHooks = [...(m.host?.listeners?.keys() || [])];
      if (m.host?.guards?.length) pHooks.push('tools/guard');
      if (m.host?.restrictions?.length) pHooks.push('tools/restrict');
      const pSections = (m.host?.sections || []).map((s) => s.name).filter(Boolean);

      pluginStates[key] = {
        status: m.status,
        error: m.error || '',
        inject: m.inject || [],
        has_client: Boolean(m.desc?.has_client),
        dsh_models: pModels,
        dsh_model_count: pModels.length,
        dsh_web_routes: pRoutes,
        dsh_search_providers: pSearch,
        dsh_commands: pCommands,
        dsh_tools: pTools,
        dsh_hooks: pHooks,
        dsh_sections: pSections,
      };
    }

    return {
      llm_providers: this.sharedServices.llm.listProviders(),
      llm_model_count: models.length,
      models,
      web_search_providers: [...this.searchProviders.values()].map((s) => ({
        id: s.provider.id,
        title: s.provider.title || s.provider.id,
        plugin_key: s.pluginKey,
        available: typeof s.provider.available === 'function' ? Boolean(s.provider.available()) : true,
      })),
      commands: [...this.commands.values()].map((c) => ({
        name: c.name,
        description: c.description,
        input: c.input,
        plugin_key: c.pluginKey,
      })),
      web_routes: this.webRoutes.map((r) => ({ kind: r.kind, path: r.path, plugin_key: r.pluginKey })),
      global_tools: [...this.globalTools.values()].map((t) => ({
        name: t.name,
        description: t.description,
        parameters: t.parameters,
        plugin_key: t.pluginKey,
      })),
      settings_namespaces: [...this.settingsMap.keys()],
      plugin_states: pluginStates,
    };
  }
}
