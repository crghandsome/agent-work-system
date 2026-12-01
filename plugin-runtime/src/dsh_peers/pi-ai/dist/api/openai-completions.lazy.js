import { createAssistantMessageEventStream } from '../index.js';

function flattenText(content) {
  if (typeof content === 'string') return content;
  if (!Array.isArray(content)) return content == null ? '' : String(content);
  return content
    .map((b) => {
      if (typeof b === 'string') return b;
      if (b && typeof b === 'object') {
        if (b.type === 'text') return String(b.text || '');
        if (b.type === 'image') return '[image]';
      }
      return '';
    })
    .filter(Boolean)
    .join('\n');
}

function toWireTools(tools) {
  if (!Array.isArray(tools) || !tools.length) return [];
  return tools.map((t) => ({
    type: 'function',
    function: {
      name: t.name,
      description: t.description || '',
      parameters: t.parameters || { type: 'object', properties: {} },
    },
  }));
}

function buildWireMessages(context) {
  const msgs = [];
  const toolMap = new Map();

  if (typeof context?.systemPrompt === 'string' && context.systemPrompt.trim()) {
    msgs.push({ role: 'system', content: context.systemPrompt });
  }
  if (Array.isArray(context?.tools)) {
    for (const t of context.tools) {
      if (t?.name) toolMap.set(t.name, t);
    }
  }

  for (const m of context?.messages || []) {
    if (!m) continue;
    if (m.role === 'system') {
      if (Array.isArray(m.toolsRemoved)) {
        for (const r of m.toolsRemoved) {
          if (r?.name) toolMap.delete(r.name);
        }
      }
      if (Array.isArray(m.toolsAdded)) {
        for (const t of m.toolsAdded) {
          if (t?.name) toolMap.set(t.name, t);
        }
      }
      const text = flattenText(m.content);
      if (text) msgs.push({ role: 'system', content: text });
      continue;
    }

    if (m.role === 'user') {
      if (Array.isArray(m.content) && m.content.some((b) => b?.type === 'image')) {
        const parts = m.content.map((b) => {
          if (b?.type === 'image') {
            const url = b.data?.startsWith('data:')
              ? b.data
              : `data:${b.mimeType || 'image/png'};base64,${b.data || ''}`;
            return { type: 'image_url', image_url: { url } };
          }
          return { type: 'text', text: b?.text ?? '' };
        });
        msgs.push({ role: 'user', content: parts });
      } else {
        msgs.push({ role: 'user', content: flattenText(m.content) });
      }
      continue;
    }

    if (m.role === 'assistant') {
      if (typeof m.content === 'string') {
        msgs.push({ role: 'assistant', content: m.content });
        continue;
      }
      const blocks = Array.isArray(m.content) ? m.content : [];
      const text = blocks.filter((b) => b?.type === 'text').map((b) => b.text || '').join('');
      const toolCalls = blocks
        .filter((b) => b?.type === 'toolCall')
        .map((b) => ({
          id: b.id,
          type: 'function',
          function: {
            name: b.name,
            arguments: typeof b.arguments === 'string' ? b.arguments : JSON.stringify(b.arguments || {}),
          },
        }));
      const msgObj = { role: 'assistant', content: text || null };
      if (toolCalls.length) msgObj.tool_calls = toolCalls;
      if (!text && !toolCalls.length) msgObj.content = '';
      msgs.push(msgObj);
      continue;
    }

    if (m.role === 'toolResult' || m.role === 'tool') {
      msgs.push({
        role: 'tool',
        tool_call_id: m.toolCallId || m.tool_call_id || '',
        content: flattenText(m.content),
      });
    }
  }

  return { messages: msgs, tools: toWireTools([...toolMap.values()]) };
}

function mapFinishReason(rawReason, hasToolCalls) {
  if (rawReason === 'tool_calls' || (hasToolCalls && (!rawReason || rawReason === 'stop'))) {
    return 'toolUse';
  }
  if (rawReason === 'length' || rawReason === 'max_tokens') return 'length';
  if (rawReason === 'content_filter') return 'error';
  return 'stop';
}

function parseToolArgs(rawArgs) {
  const s = String(rawArgs || '').trim();
  if (!s) return { parsed: {}, error: undefined };
  try {
    return { parsed: JSON.parse(s), error: undefined };
  } catch (err) {
    return { parsed: {}, error: err?.message || 'Invalid JSON tool arguments' };
  }
}

export function openAICompletionsApi() {
  const streamImpl = (model, context, options = {}) => {
    const out = createAssistantMessageEventStream();

    void (async () => {
      const baseUrl = String(model?.baseUrl || '').replace(/\/+$/, '');
      const url = `${baseUrl}/chat/completions`;
      const headers = new Headers();
      if (options.headers && typeof options.headers === 'object') {
        for (const [k, v] of Object.entries(options.headers)) {
          if (v !== undefined && v !== null) headers.set(k, String(v));
        }
      }
      headers.set('content-type', 'application/json');
      if (options.apiKey) {
        headers.set('Authorization', `Bearer ${options.apiKey}`);
      }

      const { messages, tools } = buildWireMessages(context);
      const body = {
        model: model.id,
        messages,
        stream: true,
        stream_options: { include_usage: true },
      };
      if (tools.length) body.tools = tools;
      if (typeof options.temperature === 'number') body.temperature = options.temperature;
      if (typeof options.maxTokens === 'number' && options.maxTokens > 0) {
        body.max_tokens = options.maxTokens;
      }
      if (options.reasoning && options.reasoning !== 'off' && model?.compat?.supportsReasoningEffort !== false) {
        const mapped = model?.thinkingLevelMap?.[options.reasoning];
        if (mapped !== null) {
          body.reasoning_effort = typeof mapped === 'string' && mapped ? mapped : options.reasoning;
        }
      }

      const contentBlocks = [];
      let nextIndex = 0;
      let thinkingIdx = -1;
      let thinkingBuf = '';
      let textIdx = -1;
      let textBuf = '';
      const toolAccum = new Map();
      let finishReason = 'stop';
      let usage = { input: 0, output: 0, totalTokens: 0, cacheRead: 0, cacheWrite: 0 };

      const makePartial = () => ({
        role: 'assistant',
        model: model.id,
        provider: model.provider,
        api: model.api || 'openai-completions',
        content: [...contentBlocks],
        stopReason: finishReason,
        usage,
      });

      const ensureThinkingOpen = () => {
        if (thinkingIdx >= 0) return;
        thinkingIdx = nextIndex++;
        contentBlocks[thinkingIdx] = { type: 'thinking', thinking: '' };
        out.push({ type: 'thinking_start', contentIndex: thinkingIdx, partial: makePartial() });
      };

      const closeThinking = () => {
        if (thinkingIdx < 0) return;
        contentBlocks[thinkingIdx] = { type: 'thinking', thinking: thinkingBuf };
        out.push({ type: 'thinking_end', contentIndex: thinkingIdx, content: thinkingBuf, partial: makePartial() });
        thinkingIdx = -1;
      };

      const ensureTextOpen = () => {
        if (textIdx >= 0) return;
        textIdx = nextIndex++;
        contentBlocks[textIdx] = { type: 'text', text: '' };
        out.push({ type: 'text_start', contentIndex: textIdx, partial: makePartial() });
      };

      const closeText = () => {
        if (textIdx < 0) return;
        contentBlocks[textIdx] = { type: 'text', text: textBuf };
        out.push({ type: 'text_end', contentIndex: textIdx, content: textBuf, partial: makePartial() });
        textIdx = -1;
      };

      try {
        const resp = await fetch(url, {
          method: 'POST',
          headers,
          body: JSON.stringify(body),
          signal: options.signal,
        });

        if (!resp.ok) {
          const errText = await resp.text().catch(() => '');
          const msg = `${resp.status} ${errText || resp.statusText}`.trim();
          const errMsg = {
            role: 'assistant',
            model: model.id,
            provider: model.provider,
            api: model.api || 'openai-completions',
            content: [],
            stopReason: 'error',
            errorMessage: msg,
            usage,
          };
          out.push({ type: 'error', error: errMsg });
          out.end(errMsg);
          return;
        }

        out.push({ type: 'start', partial: makePartial() });

        const ctype = String(resp.headers.get('content-type') || '').toLowerCase();
        if (ctype.includes('application/json')) {
          const data = await resp.json();
          const msg = data?.choices?.[0]?.message || {};
          const rc = msg.reasoning_content || '';
          const txt = msg.content || '';
          const tcs = Array.isArray(msg.tool_calls) ? msg.tool_calls : [];
          if (rc) {
            ensureThinkingOpen();
            thinkingBuf += rc;
            contentBlocks[thinkingIdx].thinking = thinkingBuf;
            out.push({ type: 'thinking_delta', contentIndex: thinkingIdx, delta: rc, partial: makePartial() });
            closeThinking();
          }
          if (txt) {
            ensureTextOpen();
            textBuf += txt;
            contentBlocks[textIdx].text = textBuf;
            out.push({ type: 'text_delta', contentIndex: textIdx, delta: txt, partial: makePartial() });
            closeText();
          }
          for (const tc of tcs) {
            const idx = nextIndex++;
            const argsRaw = tc?.function?.arguments || '{}';
            const { parsed, error } = parseToolArgs(argsRaw);
            const block = {
              type: 'toolCall',
              id: tc.id || `call_${idx}`,
              name: tc?.function?.name || '',
              arguments: parsed,
              ...(error ? { argumentsError: error } : {}),
            };
            contentBlocks[idx] = block;
            out.push({ type: 'toolcall_start', contentIndex: idx, partial: makePartial() });
            out.push({ type: 'toolcall_delta', contentIndex: idx, delta: typeof argsRaw === 'string' ? argsRaw : JSON.stringify(argsRaw), partial: makePartial() });
            out.push({ type: 'toolcall_end', contentIndex: idx, toolCall: block, partial: makePartial() });
          }
          if (data?.usage) {
            const u = data.usage;
            usage = {
              input: u.prompt_tokens || 0,
              output: u.completion_tokens || 0,
              totalTokens: u.total_tokens || ((u.prompt_tokens || 0) + (u.completion_tokens || 0)),
              cacheRead: u.prompt_tokens_details?.cached_tokens || 0,
              cacheWrite: 0,
            };
          }
          finishReason = mapFinishReason(data?.choices?.[0]?.finish_reason, tcs.length > 0);
          const doneMsg = makePartial();
          out.push({ type: 'done', message: doneMsg });
          out.end(doneMsg);
          return;
        }

        const reader = resp.body.getReader();
        const decoder = new TextDecoder();
        let sseBuf = '';

        const handleSseData = (rawData) => {
          if (!rawData || rawData === '[DONE]') return;
          let obj = null;
          try {
            obj = JSON.parse(rawData);
          } catch {
            return;
          }
          if (obj?.usage) {
            const u = obj.usage;
            usage = {
              input: u.prompt_tokens ?? usage.input ?? 0,
              output: u.completion_tokens ?? usage.output ?? 0,
              totalTokens: u.total_tokens ?? ((u.prompt_tokens || 0) + (u.completion_tokens || 0)),
              cacheRead: u.prompt_tokens_details?.cached_tokens ?? usage.cacheRead ?? 0,
              cacheWrite: usage.cacheWrite ?? 0,
            };
          }
          if (obj?.error) {
            const errStr = typeof obj.error === 'string' ? obj.error : (obj.error.message || JSON.stringify(obj.error));
            throw new Error(errStr);
          }
          const choice = obj?.choices?.[0];
          if (!choice) return;
          if (choice.finish_reason) {
            finishReason = mapFinishReason(choice.finish_reason, toolAccum.size > 0);
          }
          const delta = choice.delta || {};
          if (typeof delta.reasoning_content === 'string' && delta.reasoning_content.length > 0) {
            closeText();
            ensureThinkingOpen();
            thinkingBuf += delta.reasoning_content;
            contentBlocks[thinkingIdx].thinking = thinkingBuf;
            out.push({ type: 'thinking_delta', contentIndex: thinkingIdx, delta: delta.reasoning_content, partial: makePartial() });
          }
          if (typeof delta.content === 'string' && delta.content.length > 0) {
            closeThinking();
            ensureTextOpen();
            textBuf += delta.content;
            contentBlocks[textIdx].text = textBuf;
            out.push({ type: 'text_delta', contentIndex: textIdx, delta: delta.content, partial: makePartial() });
          }
          if (Array.isArray(delta.tool_calls)) {
            closeThinking();
            closeText();
            for (const tc of delta.tool_calls) {
              const slot = tc.index ?? 0;
              let rec = toolAccum.get(slot);
              if (!rec) {
                const cIdx = nextIndex++;
                rec = {
                  contentIndex: cIdx,
                  id: tc.id || `call_${slot}`,
                  name: tc?.function?.name || '',
                  argsRaw: '',
                };
                toolAccum.set(slot, rec);
                contentBlocks[cIdx] = { type: 'toolCall', id: rec.id, name: rec.name, arguments: {} };
                out.push({ type: 'toolcall_start', contentIndex: cIdx, partial: makePartial() });
              }
              if (tc.id) rec.id = tc.id;
              if (tc?.function?.name) rec.name = tc.function.name;
              contentBlocks[rec.contentIndex].id = rec.id;
              contentBlocks[rec.contentIndex].name = rec.name;
              if (typeof tc?.function?.arguments === 'string' && tc.function.arguments.length > 0) {
                rec.argsRaw += tc.function.arguments;
                out.push({
                  type: 'toolcall_delta',
                  contentIndex: rec.contentIndex,
                  delta: tc.function.arguments,
                  partial: makePartial(),
                });
              }
            }
          }
        };

        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          sseBuf += decoder.decode(value, { stream: true });
          let nl = sseBuf.indexOf('\n');
          while (nl >= 0) {
            const line = sseBuf.slice(0, nl).replace(/\r$/, '');
            sseBuf = sseBuf.slice(nl + 1);
            if (line.startsWith('data:')) {
              handleSseData(line.slice(5).trim());
            }
            nl = sseBuf.indexOf('\n');
          }
        }
        if (sseBuf.trim().startsWith('data:')) {
          handleSseData(sseBuf.trim().slice(5).trim());
        }

        closeThinking();
        closeText();
        for (const rec of toolAccum.values()) {
          const { parsed, error } = parseToolArgs(rec.argsRaw);
          const block = {
            type: 'toolCall',
            id: rec.id,
            name: rec.name,
            arguments: parsed,
            ...(error ? { argumentsError: error } : {}),
          };
          contentBlocks[rec.contentIndex] = block;
          out.push({ type: 'toolcall_end', contentIndex: rec.contentIndex, toolCall: block, partial: makePartial() });
        }
        if (toolAccum.size > 0 && finishReason === 'stop') {
          finishReason = 'toolUse';
        }

        const doneMsg = makePartial();
        out.push({ type: 'done', message: doneMsg });
        out.end(doneMsg);
      } catch (err) {
        const msg = err?.message || String(err);
        const errMsg = {
          role: 'assistant',
          model: model?.id || '',
          provider: model?.provider || '',
          api: model?.api || 'openai-completions',
          content: [],
          stopReason: options.signal?.aborted ? 'aborted' : 'error',
          errorMessage: msg,
          usage,
        };
        out.push({ type: 'error', error: errMsg });
        out.end(errMsg);
      }
    })();

    return out;
  };

  return {
    stream: streamImpl,
    streamSimple: streamImpl,
  };
}

export default { openAICompletionsApi };
