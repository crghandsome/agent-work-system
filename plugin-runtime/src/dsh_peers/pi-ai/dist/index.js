import { randomUUID } from 'node:crypto';
import { openAICompletionsApi } from './api/openai-completions.lazy.js';

export function createAssistantMessageEventStream() {
  const queue = [];
  const waiters = [];
  let finished = false;
  let finalResult;
  let doneResolve;
  const donePromise = new Promise((res) => {
    doneResolve = res;
  });

  const wake = () => {
    while (waiters.length && (queue.length || finished)) {
      const next = waiters.shift();
      if (queue.length) next.resolve({ value: queue.shift(), done: false });
      else next.resolve({ value: undefined, done: true });
    }
  };

  return {
    push(event) {
      if (finished) return;
      queue.push(event);
      wake();
    },
    end(result) {
      if (finished) return;
      finished = true;
      finalResult = result;
      doneResolve(result);
      wake();
    },
    error(err) {
      if (finished) return;
      finished = true;
      queue.push({
        type: 'error',
        error: {
          role: 'assistant',
          stopReason: 'error',
          errorMessage: err?.message || String(err),
          content: [],
          usage: { input: 0, output: 0, totalTokens: 0, cacheRead: 0, cacheWrite: 0 },
        },
      });
      doneResolve(undefined);
      wake();
    },
    result: () => donePromise.then(() => finalResult),
    [Symbol.asyncIterator]() {
      return {
        next() {
          if (queue.length) return Promise.resolve({ value: queue.shift(), done: false });
          if (finished) return Promise.resolve({ value: undefined, done: true });
          return new Promise((resolve) => waiters.push({ resolve }));
        },
      };
    },
  };
}

export function createProvider(def = {}) {
  return {
    ...def,
    getModels: typeof def.getModels === 'function' ? def.getModels : () => (Array.isArray(def.models) ? def.models : []),
  };
}

export function createModels(auth = {}) {
  const providers = new Map();

  const resolveCredentialFor = async (provider, model) => {
    const p = providers.get(provider?.id || model?.provider);
    if (!p?.auth?.apiKey?.resolve) return undefined;
    try {
      const res = await p.auth.apiKey.resolve({
        credential: auth?.credentials ? await auth.credentials.read(p.id) : undefined,
        authContext: auth?.authContext,
      });
      return res?.auth?.apiKey;
    } catch {
      return undefined;
    }
  };

  return {
    providers,
    setProvider(provider) {
      if (!provider || !provider.id) return;
      providers.set(provider.id, provider);
    },
    getProvider(id) {
      return providers.get(id);
    },
    getModels(providerId) {
      const p = providers.get(providerId);
      if (!p) return [];
      const list = typeof p.getModels === 'function' ? p.getModels() : p.models;
      return Array.isArray(list) ? list : [];
    },
    getModel(providerId, modelId) {
      const list = this.getModels(providerId);
      return list.find((m) => m && m.id === modelId);
    },
    streamSimple(model, context, options = {}) {
      const p = providers.get(model?.provider) || providers.get(options?.provider);
      const apiImpl = p?.api || openAICompletionsApi();
      const callStream = apiImpl.streamSimple || apiImpl.stream;
      if (options.apiKey !== undefined) {
        return callStream(model, context, options);
      }
      const out = createAssistantMessageEventStream();
      void (async () => {
        const key = await resolveCredentialFor(p, model);
        const src = callStream(model, context, key ? { ...options, apiKey: key } : options);
        for await (const ev of src) out.push(ev);
        out.end();
      })();
      return out;
    },
  };
}

export function isContextOverflow(message, _contextWindow) {
  if (!message) return false;
  const msg = typeof message === 'string'
    ? message
    : `${message.errorMessage || ''} ${typeof message.content === 'string' ? message.content : ''}`;
  return /context.?length|context.?window|maximum context|too long|CONTEXT_OVERFLOW|11128/i.test(msg);
}

export function contentText(content) {
  if (typeof content === 'string') return content;
  if (!Array.isArray(content)) return '';
  return content.filter((b) => b?.type === 'text').map((b) => b.text || '').join('');
}

export function getSystemMessageText(msg) {
  return contentText(msg?.content);
}

export function renderSystemMessageUpdate(text) {
  return String(text || '');
}

export function uuidv7() {
  return randomUUID();
}

export { openAICompletionsApi };
export default {
  createAssistantMessageEventStream,
  createProvider,
  createModels,
  isContextOverflow,
  contentText,
  getSystemMessageText,
  renderSystemMessageUpdate,
  uuidv7,
  openAICompletionsApi,
};
