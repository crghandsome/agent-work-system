import { createModels } from '@earendil-works/pi-ai';
import { LlmAdapter, LlmError, ReasoningEffortId } from '@deepseek-ai/dsh-llm';

const THINKING_LEVELS = ['off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'];

function getSupportedThinkingLevels(model) {
  if (!model?.reasoning) return ['off'];
  return THINKING_LEVELS.filter((level) => {
    const mapped = model.thinkingLevelMap?.[level];
    if (mapped === null) return false;
    if (level === 'xhigh' || level === 'max') return mapped !== undefined;
    return true;
  });
}

function resolveReasoningLevel(model, effort) {
  if (effort === undefined) return undefined;
  if (getSupportedThinkingLevels(model).includes(effort)) return effort;
  throw new LlmError(
    `pi-ai provider "${model.provider}" model "${model.id}" does not support reasoning effort "${effort}"`,
    'UNSUPPORTED_REASONING_EFFORT',
  );
}

function describableReasoningLevel(model, effort) {
  if (effort === undefined) return undefined;
  return getSupportedThinkingLevels(model).includes(effort) ? effort : undefined;
}

function reasoningInfo(model, defaultLevel) {
  if (!model?.reasoning) return {};
  return {
    reasoning: {
      efforts: getSupportedThinkingLevels(model).map((level) => ({
        id: ReasoningEffortId(level),
        name: `${level.charAt(0).toUpperCase()}${level.slice(1)}`,
      })),
      ...(defaultLevel === undefined ? {} : { defaultEffort: ReasoningEffortId(defaultLevel) }),
    },
  };
}

function conversationUpdates(model) {
  const compat = model?.compat;
  if (!compat || !compat.supportsMidConvoSystemMessages) return {};
  return { systemPromptUpdate: 'in-history' };
}

function flattenText(msg) {
  if (typeof msg?.content === 'string') return msg.content;
  if (!Array.isArray(msg?.content)) return '';
  return msg.content
    .filter((b) => b && (b.type === 'text' || typeof b === 'string'))
    .map((b) => (typeof b === 'string' ? b : b.text || ''))
    .join('\n');
}

function toModernPiContext(options) {
  const systemParts = [];
  if (typeof options.system === 'string' && options.system.trim()) {
    systemParts.push(options.system);
  }
  const restMessages = [];
  let inLead = true;
  for (const m of options.messages || []) {
    if (!m) continue;
    if (inLead && m.role === 'system') {
      const t = flattenText(m);
      if (t) systemParts.push(t);
      continue;
    }
    inLead = false;
    if (m.role === 'system') {
      const t = flattenText(m);
      if (t) restMessages.push({ role: 'system', content: t, timestamp: 0 });
      continue;
    }
    if (m.role === 'user') {
      const content = typeof m.content === 'string'
        ? [{ type: 'text', text: m.content }]
        : (Array.isArray(m.content) ? m.content : []);
      restMessages.push({ role: 'user', content, timestamp: 0 });
      continue;
    }
    if (m.role === 'assistant') {
      const content = typeof m.content === 'string'
        ? [{ type: 'text', text: m.content }]
        : (Array.isArray(m.content)
          ? m.content.map((b) => {
              if (b?.type === 'tool-call' || b?.type === 'toolCall') {
                let args = b.arguments;
                if (typeof args === 'string') {
                  try { args = JSON.parse(args); } catch { args = {}; }
                }
                return { type: 'toolCall', id: b.id, name: b.name, arguments: args || {} };
              }
              if (b?.type === 'reasoning') {
                return { type: 'thinking', thinking: b.text || b.thinking || '' };
              }
              return b;
            })
          : []);
      restMessages.push({
        role: 'assistant',
        content,
        provider: options.provider,
        model: options.model,
        api: 'openai-completions',
      });
      continue;
    }
    if (m.role === 'tool' || m.role === 'toolResult') {
      restMessages.push({
        role: 'toolResult',
        toolCallId: m.toolCallId || m.tool_call_id || '',
        toolName: m.toolName || m.name || '',
        content: typeof m.content === 'string' ? [{ type: 'text', text: m.content }] : (m.content || []),
      });
    }
  }

  const toolsAdded = Array.isArray(options.tools)
    ? options.tools.map((t) => ({
        name: t.name,
        description: t.description || '',
        parameters: t.parameters || t.inputSchema || { type: 'object', properties: {} },
      }))
    : [];

  const leadingSystem = {
    role: 'system',
    content: systemParts.filter(Boolean).join('\n\n'),
    ...(toolsAdded.length ? { toolsAdded } : {}),
    timestamp: 0,
  };

  return {
    messages: [leadingSystem, ...restMessages],
  };
}

function mapUsage(u = {}) {
  return {
    inputTokens: u.input || 0,
    outputTokens: u.output || 0,
    totalTokens: u.totalTokens || ((u.input || 0) + (u.output || 0)),
    ...(u.cacheRead > 0 ? { cacheReadTokens: u.cacheRead } : {}),
    ...(u.cacheWrite > 0 ? { cacheWriteTokens: u.cacheWrite } : {}),
  };
}

export class PiAiAdapter extends LlmAdapter {
  constructor(config) {
    super();
    this.config = config;
    this.snapshot = undefined;
  }

  current() {
    const profiles = this.config.profiles();
    if (this.snapshot?.profiles === profiles) return this.snapshot;
    const models = createModels(this.config.auth);
    for (const profile of profiles.values()) {
      if (profile.piProvider !== undefined) models.setProvider(profile.piProvider);
    }
    this.snapshot = { profiles, models };
    return this.snapshot;
  }

  profileOf(snapshot, provider) {
    const profile = snapshot.profiles.get(provider);
    if (!profile) {
      throw new LlmError(`pi-ai adapter does not own provider "${provider}"`, 'NO_ADAPTER');
    }
    return profile;
  }

  modelOf(snapshot, provider, model) {
    const profile = this.profileOf(snapshot, provider);
    const failure = profile.modelErrors?.get?.(model) ?? (profile.piProvider === undefined ? profile.catalogError : undefined);
    if (failure !== undefined) throw new LlmError(failure, 'INVALID_CONFIG');
    const resolved = snapshot.models.getModel(provider, model);
    if (!resolved) {
      throw new LlmError(`pi-ai provider "${provider}" has no configured model "${model}"`, 'UNKNOWN_MODEL');
    }
    return resolved;
  }

  providerInfo(provider) {
    return {
      id: provider,
      name: this.current().profiles.get(provider)?.displayName ?? provider,
    };
  }

  providerRetryPolicy(provider) {
    return this.current().profiles.get(provider)?.retryPolicy;
  }

  async listModels(provider) {
    const snapshot = this.current();
    const profile = this.profileOf(snapshot, provider);
    try {
      await this.config.resolveApiKey(provider, profile);
    } catch (err) {
      if (err instanceof LlmError && err.code === 'MISSING_CREDENTIAL') return [];
      throw err;
    }
    return snapshot.models.getModels(provider).map((model) => ({
      provider,
      id: model.id,
      name: model.name,
      inputModalities: [...(model.input || ['text'])],
    }));
  }

  async resolveModel(provider, model, _signal) {
    const snapshot = this.current();
    return this.modelInfo(snapshot, provider, model);
  }

  modelInfo(snapshot, provider, model) {
    const profile = this.profileOf(snapshot, provider);
    const resolvedModel = this.modelOf(snapshot, provider, model);
    const defaultLevel = describableReasoningLevel(resolvedModel, profile.reasoning);
    const configuredMaxTokens = profile.configuredMaxTokens?.get?.(model);
    return {
      provider,
      id: model,
      name: resolvedModel.name,
      inputModalities: [...(resolvedModel.input || ['text'])],
      context: { contextWindow: resolvedModel.contextWindow },
      ...(configuredMaxTokens === undefined ? { ...(resolvedModel.maxTokens ? { defaultMaxTokens: resolvedModel.maxTokens } : {}) } : { defaultMaxTokens: configuredMaxTokens }),
      ...reasoningInfo(resolvedModel, defaultLevel),
      ...conversationUpdates(resolvedModel),
    };
  }

  prepareCall(provider, model, _signal) {
    const snapshot = this.current();
    return Promise.resolve({
      model: this.modelInfo(snapshot, provider, model),
      stream: (options) => this.streamWithSnapshot(options, snapshot),
    });
  }

  stream(options) {
    return this.streamWithSnapshot(options, this.current());
  }

  async *streamWithSnapshot(options, snapshot) {
    const profile = this.profileOf(snapshot, options.provider);
    const model = this.modelOf(snapshot, options.provider, options.model);
    const reasoning = resolveReasoningLevel(model, options.reasoningEffort ?? profile.reasoning);
    const enabledReasoning = reasoning === 'off' ? undefined : reasoning;
    const apiKey = await this.config.resolveApiKey(options.provider, profile);
    const context = toModernPiContext(options);

    const headers = {};
    if (profile.headers && typeof profile.headers === 'object') {
      for (const [k, v] of Object.entries(profile.headers)) headers[k] = v;
    }
    if (typeof this.config.prepareHeaders === 'function') {
      const hdr = new Headers(headers);
      const outHdr = this.config.prepareHeaders({
        provider: options.provider,
        model: options.model,
        baseURL: model.baseUrl,
        ...(options.sessionId === undefined ? {} : { sessionId: options.sessionId }),
      }, hdr);
      if (outHdr) {
        for (const [k, v] of outHdr.entries()) headers[k] = v;
      }
    }

    const events = snapshot.models.streamSimple(model, context, {
      provider: options.provider,
      apiKey,
      ...(enabledReasoning === undefined ? {} : { reasoning: enabledReasoning }),
      ...(options.temperature === undefined ? {} : { temperature: options.temperature }),
      ...(options.maxTokens === undefined ? {} : { maxTokens: options.maxTokens }),
      ...(options.sessionId === undefined ? {} : { sessionId: String(options.sessionId) }),
      signal: options.signal,
      headers,
    });

    const toolIds = new Map();
    for await (const event of events) {
      switch (event.type) {
        case 'text_start':
          yield { type: 'block-start', index: event.contentIndex, blockType: 'text' };
          break;
        case 'text_delta':
          yield { type: 'text-delta', index: event.contentIndex, text: event.delta };
          break;
        case 'text_end':
          yield { type: 'block-end', index: event.contentIndex, block: { type: 'text', text: event.content } };
          break;
        case 'thinking_start':
          yield { type: 'block-start', index: event.contentIndex, blockType: 'reasoning' };
          break;
        case 'thinking_delta':
          yield { type: 'reasoning-delta', index: event.contentIndex, text: event.delta };
          break;
        case 'thinking_end':
          yield { type: 'block-end', index: event.contentIndex, block: { type: 'reasoning', text: event.content } };
          break;
        case 'toolcall_start': {
          const partial = event.partial?.content?.[event.contentIndex];
          toolIds.set(event.contentIndex, { id: partial?.id || '', name: partial?.name || '' });
          yield { type: 'block-start', index: event.contentIndex, blockType: 'tool-call' };
          break;
        }
        case 'toolcall_delta': {
          const known = toolIds.get(event.contentIndex);
          yield {
            type: 'tool-call-delta',
            index: event.contentIndex,
            id: known?.id || '',
            ...(known?.name ? { name: known.name } : {}),
            argumentsDelta: event.delta,
          };
          break;
        }
        case 'toolcall_end':
          yield {
            type: 'block-end',
            index: event.contentIndex,
            block: {
              type: 'tool-call',
              id: event.toolCall.id,
              name: event.toolCall.name,
              arguments: JSON.stringify(event.toolCall.arguments || {}),
            },
          };
          break;
        case 'done':
          yield { type: 'usage', usage: mapUsage(event.message?.usage) };
          yield { type: 'finish', reason: { kind: event.message?.stopReason === 'toolUse' ? 'tool-calls' : (event.message?.stopReason === 'length' ? 'max-tokens' : 'stop') } };
          return;
        case 'error':
          yield { type: 'usage', usage: mapUsage(event.error?.usage) };
          yield {
            type: 'finish',
            reason: {
              kind: 'error',
              failure: {
                message: event.error?.errorMessage || 'Upstream provider error',
                code: 'PI_AI_ERROR',
              },
            },
          };
          return;
      }
    }
  }
}

export default { PiAiAdapter };
