export const ACCOUNT_QUOTA_EXCEEDED_CODE = 'ACCOUNT_QUOTA_EXCEEDED';
export const QUOTA_EXCEEDED_CODE = 'QUOTA_EXCEEDED';
export const CONTEXT_WINDOW_EXCEEDED_CODE = 'CONTEXT_WINDOW_EXCEEDED';
export const EMPTY_RESPONSE_CODE = 'EMPTY_RESPONSE';
export const IMAGE_OFFLOAD_REQUIRED_CODE = 'IMAGE_OFFLOAD_REQUIRED';
export const INVALID_CREDENTIAL_CODE = 'INVALID_CREDENTIAL';
export const APP_IDENTITY = 'deepseek-harness';
export const CONTEXT_SUMMARY_MAX_CHARS = 32000;

export class LlmError extends Error {
  constructor(message, code = 'LLM_ERROR', extra = {}) {
    super(message, extra?.cause ? { cause: extra.cause } : undefined);
    this.name = 'LlmError';
    this.code = code;
    if (extra && typeof extra === 'object') {
      for (const [k, v] of Object.entries(extra)) {
        if (k !== 'cause') this[k] = v;
      }
    }
  }
}

export const HarnessError = LlmError;

export function isHarnessError(err) {
  return err instanceof LlmError;
}

export const ReasoningEffortId = (val) => String(val);
export const LlmAttemptId = (val) => String(val);
export const MessageId = (val) => String(val);
export const ProviderRequestId = (val) => String(val);
export const ToolCallId = (val) => String(val);

export function createUserMessage(textOrBlocks) {
  const content = typeof textOrBlocks === 'string'
    ? [{ type: 'text', text: textOrBlocks }]
    : (Array.isArray(textOrBlocks) ? textOrBlocks : []);
  return { role: 'user', content };
}

export function createSystemMessage(text) {
  return { role: 'system', content: [{ type: 'text', text: String(text || '') }] };
}

export function createDeveloperMessage(blocks) {
  return { role: 'developer', content: Array.isArray(blocks) ? blocks : [{ type: 'text', text: String(blocks || '') }] };
}

export function createAssistantMessage(blocks) {
  return { role: 'assistant', content: Array.isArray(blocks) ? blocks : [{ type: 'text', text: String(blocks || '') }] };
}

export function createToolResultMessage(toolCallId, content, isError = false) {
  return {
    role: 'tool',
    toolCallId,
    isError: Boolean(isError),
    content: typeof content === 'string' ? [{ type: 'text', text: content }] : content,
  };
}

export function resolveRetryPolicy(policy, _label) {
  if (!policy || typeof policy !== 'object') {
    return { mode: 'normal', maxRetries: 3 };
  }
  return {
    mode: policy.mode || 'normal',
    maxRetries: Number.isFinite(policy.maxRetries) ? policy.maxRetries : 3,
  };
}

export function attributionHeaders() {
  return {};
}

export function userAgent() {
  return 'DeepSeek-Harness/0.2.2';
}

export function isContextWindowExceededError(msg) {
  return /context.?window|context.?length|maximum context|CONTEXT_WINDOW_EXCEEDED|too long/i.test(String(msg || ''));
}

export function isQuotaExceededError(msg) {
  return /quota|credit|insufficient|balance|11140|exceeded/i.test(String(msg || ''));
}

export class LlmAdapter {
  providerInfo(provider) {
    return { id: provider, name: provider };
  }
  providerRetryPolicy(_provider) {
    return undefined;
  }
  imageRequestPricing(_provider, _model) {
    return undefined;
  }
  imageRequestTarget(_provider, _model, image) {
    return { width: image?.width, height: image?.height, maxBytes: image?.bytes };
  }
  listModels(_provider) {
    return Promise.resolve([]);
  }
  resolveModel(provider, model, _signal) {
    return Promise.resolve({ provider, id: model, name: model });
  }
  async prepareCall(provider, model, signal) {
    return {
      model: await this.resolveModel(provider, model, signal),
      stream: (options) => this.stream(options),
    };
  }
}

export class LlmRuntime {}

export default {
  LlmAdapter,
  LlmError,
  LlmRuntime,
  ReasoningEffortId,
  createUserMessage,
  resolveRetryPolicy,
  attributionHeaders,
};
