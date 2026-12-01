import { isIP } from 'node:net';

// @deepseek-ai/dsh-settings helpers
export class SettingsConflictError extends Error {
  constructor(message = 'Settings conflict') {
    super(message);
    this.code = 'SETTINGS_CONFLICT';
  }
}

export class SettingsForms {}

export function redactSecrets(val) {
  return val;
}

// @deepseek-ai/dsh-host-webserver helpers
export function normalizeBindAddress(host) {
  const raw = String(host || '').trim();
  const bare = raw.startsWith('[') && raw.endsWith(']') ? raw.slice(1, -1) : raw;
  const pct = bare.indexOf('%');
  const noZone = pct >= 0 ? bare.slice(0, pct) : bare;
  if (noZone.toLowerCase() === '::ffff:127.0.0.1' || noZone === '::0.0.0.1') return '127.0.0.1';
  return noZone;
}

export function bindUrlHost(host) {
  const norm = normalizeBindAddress(host);
  if (!norm) return undefined;
  return isIP(norm) === 6 ? `[${norm}]` : norm;
}

export function isLoopbackHost(host) {
  const h = normalizeBindAddress(host).toLowerCase();
  if (!h) return false;
  if (h === 'localhost' || h === '::1') return true;
  return /^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(h);
}

export function isWildcardHost(host) {
  const h = normalizeBindAddress(host).toLowerCase();
  return h === '0.0.0.0' || h === '::';
}

export class WebServer {}
export function renderIndexInjections(html) {
  return html;
}

// @deepseek-ai/dsh-commands helpers
export const CommandDefinitionId = (v) => String(v);
export const CommandId = (v) => String(v);
export const name = 'commands';
export function parseCommand(raw) {
  const s = String(raw || '').trim();
  if (!s.startsWith('/')) return null;
  const space = s.search(/\s/);
  if (space < 0) return { name: s.slice(1).toLowerCase(), rawInput: '' };
  return { name: s.slice(1, space).toLowerCase(), rawInput: s.slice(space + 1).trim() };
}
export class CommandRuntime {}

// @deepseek-ai/dsh-web helpers
export class WebError extends Error {
  constructor(message, code = 'WEB_ERROR') {
    super(message);
    this.code = code;
  }
}
export class WebRuntime {}

export default {};
