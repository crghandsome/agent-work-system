import { randomBytes } from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';

const RETRY_DELAYS_MS = [20, 40, 80, 160, 200, 200, 200, 200];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

export async function writeFileAtomic(filename, content, options = {}) {
  const abs = path.resolve(filename);
  const dir = path.dirname(abs);
  await fs.mkdir(dir, { recursive: true, mode: options.dirMode ?? 0o700 });
  const tmp = path.join(dir, `.${path.basename(abs)}.${process.pid}.${randomBytes(4).toString('hex')}.tmp`);
  await fs.writeFile(tmp, content, { encoding: 'utf-8', mode: options.mode ?? 0o600 });
  await fs.rename(tmp, abs);
}

export async function withFileLock(filename, operation, options = {}) {
  const abs = path.resolve(filename);
  const lockPath = `${abs}.lock`;
  await fs.mkdir(path.dirname(abs), { recursive: true });
  const waitMs = Number(options.waitMs || 2000);
  const deadline = Date.now() + waitMs;
  let acquired = false;
  let attempt = 0;

  while (Date.now() <= deadline) {
    try {
      const fh = await fs.open(lockPath, 'wx', 0o600);
      await fh.close();
      acquired = true;
      break;
    } catch (err) {
      if (err?.code !== 'EEXIST') throw err;
      const delay = RETRY_DELAYS_MS[Math.min(attempt, RETRY_DELAYS_MS.length - 1)];
      attempt++;
      await sleep(delay);
    }
  }
  if (!acquired) {
    throw new Error(`Timed out acquiring lock ${lockPath}`);
  }
  try {
    return await operation();
  } finally {
    await fs.rm(lockPath, { force: true }).catch(() => {});
  }
}

export default { writeFileAtomic, withFileLock };
