import os from 'node:os';
import path from 'node:path';

export function resolveDshHome(explicit) {
  if (typeof explicit === 'string' && explicit.trim()) {
    const p = explicit.trim();
    if (p === '~') return os.homedir();
    if (p.startsWith('~/') || p.startsWith('~\\')) return path.join(os.homedir(), p.slice(2));
    return path.resolve(p);
  }
  const env = String(process.env.DSH_HOME || '').trim();
  if (env) return path.resolve(env);
  return path.join(os.homedir(), '.dsh');
}

export default { resolveDshHome };
