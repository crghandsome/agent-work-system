import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import esbuild from 'esbuild';
import { clearMountCache, inspectBundleDir } from './bundle_loader.js';

const SKIP_COPY_NAMES = new Set(['node_modules', '.git', '.DS_Store', '__pycache__']);
const SAFE_NPM_SPEC_RE = /^(@[a-z0-9-~][a-z0-9-._~]*\/)?[a-z0-9-~][a-z0-9-._~]*(@[a-z0-9-._~^>=<|+]+)?$/i;
const SAFE_KEY_RE = /^[a-zA-Z0-9_-]{2,64}$/;

function isDshBundleCandidate(pkgDir) {
  const pkgPath = path.join(pkgDir, 'package.json');
  if (!fs.existsSync(pkgPath)) return false;
  try {
    const pkg = JSON.parse(fs.readFileSync(pkgPath, 'utf-8'));
    if (pkg.dsh?.bundle || pkg.dsh?.client) return true;
    if (fs.existsSync(path.join(pkgDir, 'cordis.patch.yml'))) return true;
    if (Array.isArray(pkg.keywords) && pkg.keywords.includes('dsh-plugin')) return true;
  } catch {}
  return false;
}

function collectPackageDirsFromRoot(rootDir) {
  const out = [];
  if (!fs.existsSync(rootDir)) return out;
  let entries = [];
  try {
    entries = fs.readdirSync(rootDir, { withFileTypes: true });
  } catch {
    return out;
  }
  for (const e of entries) {
    if (e.name.startsWith('.')) continue;
    const ep = path.join(rootDir, e.name);
    let isDir = false;
    try {
      isDir = fs.statSync(ep).isDirectory();
    } catch {
      continue;
    }
    if (!isDir) continue;
    if (e.name.startsWith('@')) {
      let subEntries = [];
      try {
        subEntries = fs.readdirSync(ep, { withFileTypes: true });
      } catch {
        continue;
      }
      for (const se of subEntries) {
        if (se.name.startsWith('.')) continue;
        const sep = path.join(ep, se.name);
        try {
          if (fs.statSync(sep).isDirectory() && isDshBundleCandidate(sep)) {
            out.push(sep);
          }
        } catch {}
      }
    } else if (isDshBundleCandidate(ep)) {
      out.push(ep);
    }
  }
  return out;
}

/**
 * 扫描 DSH_HOME（plugins/ 与 profiles/<name>/node_modules/）下已安装的真实 DSH 插件包。
 */
export function scanDshHome(dshHomeDir = '/dsh-home', installedKeys = new Set()) {
  const roots = [path.join(dshHomeDir, 'plugins')];
  const profilesDir = path.join(dshHomeDir, 'profiles');
  if (fs.existsSync(profilesDir)) {
    for (const pe of fs.readdirSync(profilesDir, { withFileTypes: true })) {
      if (pe.name.startsWith('.') || pe.name === 'node_modules') continue;
      const nm = path.join(profilesDir, pe.name, 'node_modules');
      try {
        if (fs.statSync(nm).isDirectory()) roots.push(nm);
      } catch {}
    }
  }

  const seenPkg = new Map();
  for (const r of roots) {
    for (const pkgDir of collectPackageDirsFromRoot(r)) {
      try {
        const desc = inspectBundleDir(pkgDir);
        const dedupeKey = desc.package_name || desc.key;
        if (seenPkg.has(dedupeKey)) continue;
        seenPkg.set(dedupeKey, {
          key: desc.key,
          package_name: desc.package_name,
          version: desc.version,
          title: desc.title,
          description: desc.description,
          kind: desc.kind,
          has_client: desc.has_client,
          author: desc.author,
          source_dir: pkgDir,
          already_installed: installedKeys.has(desc.key),
        });
      } catch {}
    }
  }
  return [...seenPkg.values()].sort((a, b) => a.key.localeCompare(b.key));
}

function copyDirFiltered(src, dest, rootReal = '') {
  const realSrc = fs.realpathSync(src);
  const root = rootReal || realSrc;
  fs.mkdirSync(dest, { recursive: true });
  for (const entry of fs.readdirSync(realSrc, { withFileTypes: true })) {
    if (SKIP_COPY_NAMES.has(entry.name)) continue;
    const srcPath = path.join(realSrc, entry.name);
    const destPath = path.join(dest, entry.name);
    let targetReal = '';
    try {
      targetReal = fs.realpathSync(srcPath);
    } catch {
      continue;
    }
    if (!targetReal.startsWith(root)) continue;
    const st = fs.statSync(targetReal);
    if (st.isDirectory()) {
      copyDirFiltered(targetReal, destPath, root);
    } else if (st.isFile()) {
      fs.copyFileSync(targetReal, destPath);
    }
  }
}

function findBundleRoot(dirPath) {
  const check = (d) =>
    fs.existsSync(path.join(d, 'package.json')) || fs.existsSync(path.join(d, 'plugin.json'));
  if (check(dirPath)) return dirPath;
  const sub = fs
    .readdirSync(dirPath, { withFileTypes: true })
    .filter((e) => e.isDirectory() && !e.name.startsWith('.'));
  for (const e of sub) {
    const p = path.join(dirPath, e.name);
    if (check(p)) return p;
  }
  return dirPath;
}

function extractTarballToDir(tgzPath, outDir) {
  fs.mkdirSync(outDir, { recursive: true });
  execFileSync('tar', ['-xzf', tgzPath, '-C', outDir], { timeout: 30000 });
  return findBundleRoot(outDir);
}

function isHostSuppliedDep(depName) {
  const n = String(depName || '');
  return (
    n.startsWith('@deepseek-ai/')
    || n === '@earendil-works/pi-ai'
    || n === 'schemastery'
  );
}

function hasBuiltJsEntry(dirPath) {
  try {
    const desc = inspectBundleDir(dirPath);
    return Boolean(desc.entry && fs.existsSync(desc.entry));
  } catch {
    return false;
  }
}

function findTsEntry(dirPath) {
  for (const rel of ['src/index.ts', 'src/index.mts', 'src/index.tsx', 'index.ts']) {
    const p = path.join(dirPath, rel);
    if (fs.existsSync(p) && fs.statSync(p).isFile()) return p;
  }
  return '';
}

function compileTypeScriptBundleIfNeeded(dirPath) {
  if (hasBuiltJsEntry(dirPath)) return '';
  const tsEntry = findTsEntry(dirPath);
  if (!tsEntry) return '';
  let pkg = null;
  try {
    pkg = JSON.parse(fs.readFileSync(path.join(dirPath, 'package.json'), 'utf-8'));
  } catch {}
  let outRel = pkg?.exports?.['.']?.default || (typeof pkg?.exports?.['.'] === 'string' ? pkg.exports['.'] : '') || pkg?.main || './index.js';
  if (!outRel || outRel.endsWith('.ts')) outRel = './lib/index.js';
  const outFull = path.resolve(dirPath, outRel);
  if (!outFull.startsWith(path.resolve(dirPath))) return '';
  fs.mkdirSync(path.dirname(outFull), { recursive: true });
  const extDeps = Object.keys(pkg?.dependencies || {});
  try {
    esbuild.buildSync({
      entryPoints: [tsEntry],
      outfile: outFull,
      bundle: true,
      platform: 'node',
      format: 'esm',
      target: 'node22',
      sourcemap: false,
      external: ['@deepseek-ai/*', '@earendil-works/*', 'schemastery', 'node:*', ...extDeps],
      define: {
        ...(pkg?.version ? { __DSH_WORKBUDDY_VERSION__: JSON.stringify(String(pkg.version)) } : {}),
      },
    });
    return `已从 TypeScript 源码自动编译入口 ${outRel}`;
  } catch (err) {
    return `TS 自动构建失败: ${String(err?.message || err).slice(0, 200)}`;
  }
}

async function tryFetchGithubPrebuilt(gh, stagingRoot) {
  const relDir = path.join(stagingRoot, 'gh-release');
  fs.mkdirSync(relDir, { recursive: true });
  try {
    const apiUrl = `https://api.github.com/repos/${gh.owner}/${gh.repo}/releases/latest`;
    const metaResp = await fetch(apiUrl, {
      headers: { accept: 'application/vnd.github+json', 'user-agent': 'agent-wokplat' },
      signal: AbortSignal.timeout(12000),
    });
    if (metaResp.ok) {
      const release = await metaResp.json();
      const assets = Array.isArray(release?.assets) ? release.assets : [];
      const tgzAsset = assets.find((a) => /\.(?:tgz|tar\.gz)$/i.test(String(a?.name || '')) && a?.browser_download_url);
      if (tgzAsset) {
        const dl = path.join(relDir, 'release.tgz');
        const binResp = await fetch(tgzAsset.browser_download_url, { signal: AbortSignal.timeout(30000) });
        if (binResp.ok) {
          fs.writeFileSync(dl, Buffer.from(await binResp.arrayBuffer()));
          const unpacked = extractTarballToDir(dl, path.join(relDir, 'unpack'));
          if (hasBuiltJsEntry(unpacked)) return unpacked;
        }
      }
    }
  } catch {}
  return '';
}

function tryNpmPackForName(pkgName, stagingRoot) {
  if (!pkgName || !SAFE_NPM_SPEC_RE.test(pkgName)) return '';
  try {
    const packOut = path.join(stagingRoot, 'npmfallback');
    fs.mkdirSync(packOut, { recursive: true });
    const packedName = execFileSync('npm', ['pack', pkgName, '--pack-destination', packOut], {
      timeout: 30000,
      encoding: 'utf-8',
      stdio: ['ignore', 'pipe', 'pipe'],
    })
      .trim()
      .split(/\r?\n/)
      .pop()
      ?.trim();
    if (!packedName) return '';
    const unpacked = extractTarballToDir(path.join(packOut, packedName), path.join(packOut, 'unpack'));
    return hasBuiltJsEntry(unpacked) ? unpacked : '';
  } catch {
    return '';
  }
}

function installNpmDepsIfNeeded(targetDir) {
  const pkgPath = path.join(targetDir, 'package.json');
  if (!fs.existsSync(pkgPath)) return '';
  let pkg = null;
  try {
    pkg = JSON.parse(fs.readFileSync(pkgPath, 'utf-8'));
  } catch {
    return '';
  }
  const deps = pkg?.dependencies && typeof pkg.dependencies === 'object' ? Object.entries(pkg.dependencies) : [];
  const externalSpecs = deps
    .filter(([name]) => !isHostSuppliedDep(name))
    .map(([name, ver]) => `${name}@${ver}`);
  if (!externalSpecs.length) return '';
  try {
    execFileSync('npm', ['install', '--no-save', '--omit=dev', '--no-audit', '--no-fund', '--ignore-scripts', ...externalSpecs], {
      cwd: targetDir,
      timeout: 60000,
      stdio: 'pipe',
    });
    return '';
  } catch (err) {
    return `部分 npm 依赖未能自动安装（可能包含私有或仅 DSH 宿主内提供的依赖）：${String(err?.stderr || err?.message || err).slice(0, 240)}`;
  }
}

function parseGitHubTarget(spec) {
  const s = String(spec || '').trim();
  let m = s.match(/^github:([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+?)(?:\.git)?(?:#(.+))?$/i);
  if (m) return { owner: m[1], repo: m[2], ref: m[3] || 'HEAD' };
  m = s.match(/^https?:\/\/github\.com\/([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+?)(?:\.git)?(?:\/tree\/([^/?#]+))?(?:[/?#].*)?$/i);
  if (m) return { owner: m[1], repo: m[2], ref: m[3] || 'HEAD' };
  return null;
}

function assertAllowedLocalDir(dirPath, extraRoots = []) {
  const resolved = path.resolve(dirPath);
  const allowed = ['/srv/data/artifacts', '/dsh-home', '/srv/app/dsh-exports', '/tmp', ...extraRoots].map((r) =>
    path.resolve(r),
  );
  if (!allowed.some((base) => resolved === base || resolved.startsWith(base + path.sep))) {
    throw new Error(`不允许访问的路径（超出工作区与 DSH 目录范围）: ${dirPath}`);
  }
  if (!fs.existsSync(resolved) || !fs.statSync(resolved).isDirectory()) {
    throw new Error(`插件目录不存在: ${dirPath}`);
  }
  return resolved;
}

/**
 * 多渠道安装标准 DSH Bundle 到 pluginsDir/<key>/：
 * source_type: dsh_home | local_dir | staged | archive | remote
 */
export async function installBundle({
  pluginsDir,
  dshHomeDir = '/dsh-home',
  source_type,
  target,
  key_override = '',
  overwrite = false,
}) {
  const absPlugins = path.resolve(pluginsDir);
  const stagingRoot = path.join(absPlugins, '.staging', crypto.randomUUID());
  fs.mkdirSync(stagingRoot, { recursive: true });

  try {
    let extractedRoot = '';
    const stype = String(source_type || '').trim();
    const tgt = String(target || '').trim();
    if (!tgt) throw new Error('target 不能为空');

    let buildNote = '';
    if (stype === 'dsh_home') {
      let srcDir = '';
      if (path.isAbsolute(tgt) || tgt.startsWith('./') || tgt.startsWith('../') || /^[A-Za-z]:[\\/]/.test(tgt)) {
        srcDir = assertAllowedLocalDir(tgt, [dshHomeDir]);
      } else {
        const scanned = scanDshHome(dshHomeDir);
        const found = scanned.find((b) => b.package_name === tgt || b.key === tgt);
        if (!found) throw new Error(`DSH_HOME 中未找到插件: ${tgt}`);
        srcDir = found.source_dir;
      }
      const copyTarget = path.join(stagingRoot, 'pkg');
      copyDirFiltered(srcDir, copyTarget);
      extractedRoot = findBundleRoot(copyTarget);
    } else if (stype === 'local_dir' || stype === 'staged') {
      const srcDir = assertAllowedLocalDir(tgt, [dshHomeDir]);
      const copyTarget = path.join(stagingRoot, 'pkg');
      copyDirFiltered(srcDir, copyTarget);
      extractedRoot = findBundleRoot(copyTarget);
      buildNote = compileTypeScriptBundleIfNeeded(extractedRoot);
    } else if (stype === 'archive') {
      const resolvedTgz = path.resolve(tgt);
      if (!resolvedTgz.startsWith(absPlugins) && !resolvedTgz.startsWith('/tmp')) {
        throw new Error(`非法归档路径: ${tgt}`);
      }
      extractedRoot = extractTarballToDir(resolvedTgz, path.join(stagingRoot, 'unpack'));
      buildNote = compileTypeScriptBundleIfNeeded(extractedRoot);
    } else if (stype === 'remote') {
      const gh = parseGitHubTarget(tgt);
      const dlTgz = path.join(stagingRoot, 'download.tgz');
      if (gh) {
        const url = `https://codeload.github.com/${gh.owner}/${gh.repo}/tar.gz/${encodeURIComponent(gh.ref)}`;
        const resp = await fetch(url, { signal: AbortSignal.timeout(30000) });
        if (!resp.ok) throw new Error(`下载 GitHub 仓库失败: HTTP ${resp.status} (${url})`);
        fs.writeFileSync(dlTgz, Buffer.from(await resp.arrayBuffer()));
        extractedRoot = extractTarballToDir(dlTgz, path.join(stagingRoot, 'unpack'));

        // 若源码仓库缺少预编译产物（如 lib/index.js），依次尝试 GitHub Release .tgz -> npm 预编译包 -> esbuild TS 构建
        if (!hasBuiltJsEntry(extractedRoot)) {
          let pkg = null;
          try {
            pkg = JSON.parse(fs.readFileSync(path.join(extractedRoot, 'package.json'), 'utf-8'));
          } catch {}
          const ghPrebuilt = await tryFetchGithubPrebuilt(gh, stagingRoot);
          if (ghPrebuilt) {
            extractedRoot = ghPrebuilt;
            buildNote = '已自动匹配 GitHub Release 预编译产物包';
          } else {
            const npmPrebuilt = !pkg?.private && pkg?.name ? tryNpmPackForName(pkg.name, stagingRoot) : '';
            if (npmPrebuilt) {
              extractedRoot = npmPrebuilt;
              buildNote = `已自动从 npm 获取 ${pkg.name} 预编译包`;
            } else {
              buildNote = compileTypeScriptBundleIfNeeded(extractedRoot);
            }
          }
        }
      } else if (/^https?:\/\/.+\.(?:tgz|tar\.gz)(?:[?#].*)?$/i.test(tgt)) {
        const resp = await fetch(tgt, { signal: AbortSignal.timeout(30000) });
        if (!resp.ok) throw new Error(`下载远程压缩包失败: HTTP ${resp.status}`);
        fs.writeFileSync(dlTgz, Buffer.from(await resp.arrayBuffer()));
        extractedRoot = extractTarballToDir(dlTgz, path.join(stagingRoot, 'unpack'));
        buildNote = compileTypeScriptBundleIfNeeded(extractedRoot);
      } else {
        if (!SAFE_NPM_SPEC_RE.test(tgt)) {
          throw new Error(`非法的 npm 包名或远程仓库地址: ${tgt}`);
        }
        const packOut = path.join(stagingRoot, 'npmpack');
        fs.mkdirSync(packOut, { recursive: true });
        const packedName = execFileSync('npm', ['pack', tgt, '--pack-destination', packOut], {
          timeout: 45000,
          encoding: 'utf-8',
        })
          .trim()
          .split(/\r?\n/)
          .pop()
          ?.trim();
        if (!packedName) throw new Error(`npm pack 未生成文件: ${tgt}`);
        extractedRoot = extractTarballToDir(path.join(packOut, packedName), path.join(stagingRoot, 'unpack'));
        buildNote = compileTypeScriptBundleIfNeeded(extractedRoot);
      }
    } else {
      throw new Error(`不支持的安装来源类型: ${stype}`);
    }

    const preDesc = inspectBundleDir(extractedRoot);
    const key = String(key_override || preDesc.key || '').trim();
    if (!SAFE_KEY_RE.test(key)) {
      throw new Error(`推导出的插件 key 不合法 '${key}'（需 2~64 位字母数字/下划线/连字符）`);
    }

    const destDir = path.join(absPlugins, key);
    if (fs.existsSync(destDir)) {
      if (!overwrite) {
        const err = new Error(`插件 '${key}' 已安装，如需覆盖请传 overwrite=true`);
        err.statusCode = 409;
        throw err;
      }
      fs.rmSync(destDir, { recursive: true, force: true });
    }

    copyDirFiltered(extractedRoot, destDir);
    const depWarning = installNpmDepsIfNeeded(destDir);
    const combinedWarning = [buildNote, depWarning].filter(Boolean).join('；');
    clearMountCache();
    const finalDesc = inspectBundleDir(destDir);
    return { ...finalDesc, dep_warning: combinedWarning };
  } finally {
    fs.rmSync(stagingRoot, { recursive: true, force: true });
  }
}
