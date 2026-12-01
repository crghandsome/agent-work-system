import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const PEERS_DIR = path.join(path.dirname(fileURLToPath(import.meta.url)), 'dsh_peers');

const SPECIFIER_MAP = new Map([
  ['@deepseek-ai/schemastery', path.join(PEERS_DIR, 'schemastery.js')],
  ['schemastery', path.join(PEERS_DIR, 'schemastery.js')],
  ['@deepseek-ai/cordis', path.join(PEERS_DIR, 'cordis.js')],
  ['@deepseek-ai/dsh-llm', path.join(PEERS_DIR, 'dsh_llm.js')],
  ['@deepseek-ai/dsh-llm/types', path.join(PEERS_DIR, 'dsh_llm.js')],
  ['@deepseek-ai/dsh-llm/message', path.join(PEERS_DIR, 'dsh_llm.js')],
  ['@deepseek-ai/dsh-llm-pi-ai', path.join(PEERS_DIR, 'dsh_llm_pi_ai.js')],
  ['@deepseek-ai/dsh-home-paths', path.join(PEERS_DIR, 'dsh_home_paths.js')],
  ['@deepseek-ai/dsh-atomic-write', path.join(PEERS_DIR, 'dsh_atomic_write.js')],
  ['@deepseek-ai/dsh-attachment', path.join(PEERS_DIR, 'dsh_attachment.js')],
  ['@deepseek-ai/dsh-settings', path.join(PEERS_DIR, 'dsh_services_stubs.js')],
  ['@deepseek-ai/dsh-settings/types', path.join(PEERS_DIR, 'dsh_services_stubs.js')],
  ['@deepseek-ai/dsh-host-webserver', path.join(PEERS_DIR, 'dsh_services_stubs.js')],
  ['@deepseek-ai/dsh-commands', path.join(PEERS_DIR, 'dsh_services_stubs.js')],
  ['@deepseek-ai/dsh-commands/types', path.join(PEERS_DIR, 'dsh_services_stubs.js')],
  ['@deepseek-ai/dsh-web', path.join(PEERS_DIR, 'dsh_services_stubs.js')],
  ['@deepseek-ai/dsh-web/types', path.join(PEERS_DIR, 'dsh_services_stubs.js')],
  ['@deepseek-ai/dsh-tools', path.join(PEERS_DIR, 'dsh_services_stubs.js')],
  ['@deepseek-ai/dsh-error', path.join(PEERS_DIR, 'dsh_services_stubs.js')],
  ['@earendil-works/pi-ai', path.join(PEERS_DIR, 'pi-ai', 'dist', 'index.js')],
  ['@earendil-works/pi-ai/api/openai-completions', path.join(PEERS_DIR, 'pi-ai', 'dist', 'api', 'openai-completions.lazy.js')],
  ['@earendil-works/pi-ai/api/openai-completions.lazy', path.join(PEERS_DIR, 'pi-ai', 'dist', 'api', 'openai-completions.lazy.js')],
]);

export async function resolve(specifier, context, nextResolve) {
  const clean = String(specifier || '').split('?')[0];
  const mapped = SPECIFIER_MAP.get(clean);
  if (mapped) {
    return {
      url: pathToFileURL(mapped).href,
      shortCircuit: true,
    };
  }
  return nextResolve(specifier, context);
}
