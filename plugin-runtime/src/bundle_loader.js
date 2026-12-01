import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import yaml from 'js-yaml';
import { SUPPORTED_SERVICES, createHostContext } from './cordis_kernel.js';

function safeReadJson(filePath) {
  if (!fs.existsSync(filePath)) return null;
  try {
    return JSON.parse(fs.readFileSync(filePath, 'utf-8'));
  } catch {
    return null;
  }
}

function parsePatchRows(patchPath) {
  if (!fs.existsSync(patchPath)) return [];
  try {
    const parsed = yaml.load(fs.readFileSync(patchPath, 'utf-8'));
    if (!Array.isArray(parsed)) return [];
    const rows = [];
    for (const item of parsed) {
      if (item && Array.isArray(item.insert)) {
        for (const row of item.insert) {
          if (row && typeof row === 'object') rows.push(row);
        }
      } else if (item && typeof item === 'object' && (item.id || item.name)) {
        rows.push(item);
      }
    }
    return rows;
  } catch {
    return [];
  }
}

function resolveEntryPath(dirPath, pkg, patchRows) {
  const candidates = [];
  if (pkg?.exports) {
    const dot = pkg.exports['.'];
    if (typeof dot === 'string') candidates.push(dot);
    else if (dot && typeof dot === 'object' && typeof dot.default === 'string') candidates.push(dot.default);
  }
  if (typeof pkg?.main === 'string') candidates.push(pkg.main);
  for (const r of patchRows) {
    if (typeof r.name === 'string' && (r.name.startsWith('./') || r.name.startsWith('../'))) {
      candidates.push(r.name);
    }
  }
  candidates.push('./index.js', './lib/index.js');

  for (const rel of candidates) {
    const full = path.resolve(dirPath, rel);
    if (full.startsWith(path.resolve(dirPath)) && fs.existsSync(full) && fs.statSync(full).isFile()) {
      return full;
    }
  }
  return '';
}

function isEmptyStubEntry(entryPath) {
  if (!entryPath || !fs.existsSync(entryPath)) return true;
  try {
    const code = fs
      .readFileSync(entryPath, 'utf-8')
      .replace(/\/\/.*$/gm, '')
      .replace(/\/\*[\s\S]*?\*\//g, '')
      .replace(/export\s*\{[^}]*\}\s*;?/g, '')
      .trim();
    if (!code) return true;
    // DSH UI-only decoration/theme bundles ship a no-op `apply() {}`
    return /^(?:export\s+)?(?:async\s+)?function\s+apply\s*\([^)]*\)\s*\{\s*\}$/.test(code);
  } catch {
    return false;
  }
}

export function inspectBundleDir(dirPath) {
  const absDir = path.resolve(dirPath);
  if (!fs.existsSync(absDir) || !fs.statSync(absDir).isDirectory()) {
    throw new Error(`Plugin directory not found: ${dirPath}`);
  }

  const pkg = safeReadJson(path.join(absDir, 'package.json'));
  const legacy = safeReadJson(path.join(absDir, 'plugin.json'));
  if (!pkg && !legacy) {
    throw new Error(`Missing package.json or plugin.json in ${dirPath}`);
  }

  const localeZh = safeReadJson(path.join(absDir, 'locale', 'zh.json'));
  const localeEn = safeReadJson(path.join(absDir, 'locale', 'en.json'));
  const patchRel = pkg?.dsh?.bundle?.patch || './cordis.patch.yml';
  const patchPath = path.resolve(absDir, patchRel);
  const patchRows = patchPath.startsWith(absDir) ? parsePatchRows(patchPath) : [];

  const awsMeta = pkg?.dsh?.aws || {};
  const dirKey = path.basename(absDir);
  const key =
    awsMeta.key ||
    legacy?.key ||
    String(pkg?.name || dirKey)
      .replace(/^@[^/]+\//, '')
      .replace(/^aws-/, '')
      .replace(/[^a-zA-Z0-9_-]/g, '-');

  const metaZh = localeZh?.meta || {};
  const metaEn = localeEn?.meta || {};
  const title = metaZh.title || metaEn.title || pkg?.displayName || legacy?.name || pkg?.name || key;
  const description = metaZh.description || metaEn.description || pkg?.description || legacy?.description || '';
  const mechanism = awsMeta.mechanism || legacy?.mechanism || '';

  const entry = resolveEntryPath(absDir, pkg, patchRows);
  const hasClient = Boolean(
    pkg?.dsh?.client
    || pkg?.exports?.['./client']
    || fs.existsSync(path.join(absDir, 'client.js'))
    || fs.existsSync(path.join(absDir, 'lib', 'client.js')),
  );
  const mcpEntries = patchRows
    .filter((r) => String(r.name || '') === '@deepseek-ai/dsh-mcp-client' && !r.disabled)
    .map((r) => ({ id: r.id || key, ...(r.config || {}) }));

  let kind = 'host';
  if (mcpEntries.length && (!entry || isEmptyStubEntry(entry))) {
    kind = 'mcp-bundle';
  } else if (hasClient && (!entry || isEmptyStubEntry(entry))) {
    kind = 'ui-only';
  } else if (!entry && !legacy) {
    kind = 'unknown';
  }

  const patchCfg = patchRows.find((r) => r.config && typeof r.config === 'object' && String(r.name || '') !== '@deepseek-ai/dsh-mcp-client')?.config || {};
  const defaultConfig = { ...patchCfg, ...(legacy?.config || {}) };
  const entryId = String(
    patchRows.find((r) => !r.disabled && r.id && String(r.name || '') !== '@deepseek-ai/dsh-mcp-client')?.id || key,
  );
  const enabled = legacy?.enabled !== undefined
    ? Boolean(legacy.enabled)
    : (awsMeta.enabled !== undefined ? Boolean(awsMeta.enabled) : true);

  const iconCandidates = [
    pkg?.icon,
    pkg?.exports?.['./icon'],
    './icon.svg',
    './icon.png',
  ].filter(Boolean);
  let iconPath = '';
  for (const c of iconCandidates) {
    const p = path.resolve(absDir, String(c));
    if (p.startsWith(absDir) && fs.existsSync(p) && fs.statSync(p).isFile()) {
      iconPath = p;
      break;
    }
  }

  const detailRel = metaZh.detail || metaEn.detail || 'README.md';
  const detailCand = path.resolve(absDir, String(detailRel));
  const detailPath = detailCand.startsWith(absDir) && fs.existsSync(detailCand) ? detailCand : '';

  return {
    key,
    entry_id: entryId,
    enabled,
    package_name: pkg?.name || key,
    version: pkg?.version || legacy?.version || '1.0.0',
    title,
    description,
    mechanism,
    author: typeof pkg?.author === 'string' ? pkg.author : pkg?.author?.name || legacy?.author || '',
    kind,
    has_client: hasClient,
    entry,
    default_config: defaultConfig,
    mcp_entries: mcpEntries,
    extension_point: awsMeta.extension_point || legacy?.extension_point || 'WorkflowNode',
    slot_semantics: awsMeta.slot_semantics || legacy?.slot_semantics || 'single',
    config_schema: awsMeta.config_schema || legacy?.config_schema || {},
    icon_path: iconPath,
    detail_path: detailPath,
    dir: absDir,
  };
}

export function normalizeInjectDeps(rawInject) {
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

// agentScope -> { fingerprint, mounts: [...] }
const MOUNT_CACHE = new Map();
let RELOAD_EPOCH = 0;

export async function loadPluginModule(entryPath) {
  const st = fs.statSync(entryPath);
  const url = `${pathToFileURL(entryPath).href}?v=${Math.trunc(st.mtimeMs)}-${st.size}-${RELOAD_EPOCH}`;
  const mod = await import(url);
  const inject = normalizeInjectDeps(mod.inject ?? mod.default?.inject);
  const Config = mod.Config || mod.default?.Config || null;
  return { mod, inject, Config, mtimeMs: st.mtimeMs };
}

export function clearMountCache(agentScope = '') {
  RELOAD_EPOCH += 1;
  if (agentScope) {
    const cached = MOUNT_CACHE.get(agentScope);
    if (cached) {
      for (const m of cached.mounts) m.host?.dispose();
      MOUNT_CACHE.delete(agentScope);
    }
    return;
  }
  for (const cached of MOUNT_CACHE.values()) {
    for (const m of cached.mounts) m.host?.dispose();
  }
  MOUNT_CACHE.clear();
}

export async function mountAgentPlugins({ pluginsDir, storageDir, agentScope = 'default', plugins = [] }) {
  const inspected = [];
  const fpParts = [];

  for (const item of plugins) {
    const key = String(item?.key || '').trim();
    if (!key) continue;
    const slot = String(item?.slot || key);
    const cfg = item?.config && typeof item.config === 'object' ? item.config : {};
    const bundleDir = path.join(pluginsDir, key);
    let desc = null;
    let entryMtime = 0;
    let entrySize = 0;
    let err = '';
    try {
      desc = inspectBundleDir(bundleDir);
      if (desc.entry && fs.existsSync(desc.entry)) {
        const st = fs.statSync(desc.entry);
        entryMtime = Math.trunc(st.mtimeMs);
        entrySize = st.size;
      }
    } catch (e) {
      err = e?.message || String(e);
    }
    fpParts.push(`${slot}:${key}:${entryMtime}:${entrySize}:${JSON.stringify(cfg)}:${err}`);
    inspected.push({ key, slot, cfg, desc, err });
  }

  const fingerprint = fpParts.join('|');
  const existing = MOUNT_CACHE.get(agentScope);
  if (existing && existing.fingerprint === fingerprint) {
    return existing.mounts;
  }
  if (existing) {
    for (const m of existing.mounts) m.host?.dispose();
    MOUNT_CACHE.delete(agentScope);
  }

  const mounts = [];
  for (const item of inspected) {
    const { key, slot, cfg, desc, err } = item;
    if (err || !desc) {
      mounts.push({ key, slot, status: 'error', error: err || 'Bundle inspect failed', host: null, desc: null });
      continue;
    }
    if (desc.kind !== 'host' || !desc.entry) {
      mounts.push({
        key,
        slot,
        status: 'inactive',
        reason: desc.kind === 'ui-only'
          ? 'DSH 客户端 UI 插件（无后端 Host 逻辑，仅在 DSH 桌面/Web 界面生效）'
          : `插件类型 ${desc.kind} 无可执行 Host JS 入口`,
        host: null,
        desc,
      });
      continue;
    }

    const host = createHostContext({
      agentScope,
      pluginKey: key,
      entryId: desc.entry_id || key,
      storageDir,
    });
    const mergedCfg = { ...(desc.default_config || {}), ...cfg };
    try {
      const { mod, inject } = await loadPluginModule(desc.entry);
      if (inject.includes('llm') || inject.includes('webServer') || inject.includes('web-server')) {
        // Provider / daemon plugins run once in GlobalHost; do not spin duplicate background servers per Agent
        host.dispose();
        mounts.push({
          key,
          slot,
          status: 'active',
          delegatedToGlobal: true,
          host: null,
          desc,
        });
        continue;
      }
      const missing = inject.filter((d) => !SUPPORTED_SERVICES.has(d) && host.ctx.get(d) === undefined);
      if (missing.length) {
        host.dispose();
        mounts.push({
          key,
          slot,
          status: 'inactive',
          reason: `缺少服务依赖: ${missing.join(', ')}`,
          host: null,
          desc,
        });
        continue;
      }

      if (typeof mod.apply === 'function') {
        const ret = await mod.apply(host.ctx, mergedCfg);
        if (typeof ret === 'function') {
          host.ctx.effect(() => ret);
        }
      } else if (typeof mod.default === 'function') {
        try {
          // eslint-disable-next-line new-cap
          await new mod.default(host.ctx, mergedCfg);
        } catch (ctorErr) {
          if (String(ctorErr?.message || '').includes('not a constructor')) {
            await mod.default(host.ctx, mergedCfg);
          } else {
            throw ctorErr;
          }
        }
      } else {
        throw new Error(`Entry ${path.basename(desc.entry)} exports neither apply() nor default`);
      }

      await host.waitReady();
      if (host.inactiveReasons.length && !host.tools.length && !host.listeners.size && !host.guards.length) {
        const reason = host.inactiveReasons.join('; ');
        host.dispose();
        mounts.push({ key, slot, status: 'inactive', reason, host: null, desc });
        continue;
      }

      mounts.push({ key, slot, status: 'active', host, desc });
    } catch (e) {
      host.dispose();
      mounts.push({ key, slot, status: 'error', error: e?.message || String(e), host: null, desc });
    }
  }

  MOUNT_CACHE.set(agentScope, { fingerprint, mounts });
  return mounts;
}
