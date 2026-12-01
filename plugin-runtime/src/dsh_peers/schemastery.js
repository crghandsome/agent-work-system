/**
 * Lightweight `@deepseek-ai/schemastery`-compatible Schema builder & validator.
 * Supports `.volatile()`, `.default()`, `.description()`, `.role()`, `.min()`,
 * `.max()`, `.step()`, `.pattern()`, `.hidden()`, `.deprecated()`,
 * `.experimental()`, `.required()`, `.computed()`, plus recursive defaults.
 */

function cloneDefault(v) {
  if (Array.isArray(v)) return v.map(cloneDefault);
  if (v && typeof v === 'object') {
    const out = {};
    for (const [k, val] of Object.entries(v)) out[k] = cloneDefault(val);
    return out;
  }
  return v;
}

function makeSchema(type, opts = {}) {
  const fn = function validate(input) {
    let val = input;
    if (val === undefined) {
      if ('default' in fn.meta) val = cloneDefault(fn.meta.default);
      else if (type === 'object' && fn.dict) val = {};
    }
    if (type === 'object' && fn.dict) {
      const src = val && typeof val === 'object' && !Array.isArray(val) ? val : {};
      const out = { ...src };
      for (const [k, sub] of Object.entries(fn.dict)) {
        if (typeof sub === 'function') {
          const resolved = sub(src[k]);
          if (resolved !== undefined || k in src) {
            out[k] = resolved;
          }
        }
      }
      return out;
    }
    if (type === 'dict' && fn.inner) {
      const src = val && typeof val === 'object' && !Array.isArray(val) ? val : {};
      const out = {};
      for (const [k, v] of Object.entries(src)) {
        out[k] = typeof fn.inner === 'function' ? fn.inner(v) : v;
      }
      return out;
    }
    if (type === 'array' && fn.inner) {
      if (!Array.isArray(val)) return 'default' in fn.meta ? cloneDefault(fn.meta.default) : [];
      return val.map((item) => (typeof fn.inner === 'function' ? fn.inner(item) : item));
    }
    if (type === 'number' && val !== undefined && val !== null && val !== '') {
      const n = Number(val);
      return Number.isFinite(n) ? n : ('default' in fn.meta ? cloneDefault(fn.meta.default) : val);
    }
    if (type === 'boolean' && val !== undefined) {
      return Boolean(val);
    }
    if (type === 'string' && val !== undefined && val !== null) {
      return String(val);
    }
    if (type === 'transform' && typeof fn._transform === 'function') {
      const innerVal = typeof fn.inner === 'function' ? fn.inner(val) : val;
      return fn._transform(innerVal);
    }
    return val;
  };

  fn.type = type;
  fn.dict = opts.dict || null;
  fn.inner = opts.inner || null;
  fn.list = opts.list || null;
  fn.value = opts.value;
  fn._transform = opts.transform || null;
  fn.meta = { ...(opts.meta || {}) };

  const derive = (patchMeta = {}, patchOpts = {}) =>
    makeSchema(type, {
      dict: 'dict' in patchOpts ? patchOpts.dict : fn.dict,
      inner: 'inner' in patchOpts ? patchOpts.inner : fn.inner,
      list: 'list' in patchOpts ? patchOpts.list : fn.list,
      value: 'value' in patchOpts ? patchOpts.value : fn.value,
      transform: 'transform' in patchOpts ? patchOpts.transform : fn._transform,
      meta: { ...fn.meta, ...patchMeta },
    });

  fn.default = (v) => derive({ default: v });
  fn.description = (d) => derive({ description: d });
  fn.role = (r) => derive({ role: r });
  fn.min = (n) => derive({ min: n });
  fn.max = (n) => derive({ max: n });
  fn.step = (n) => derive({ step: n });
  fn.pattern = (p) => derive({ pattern: p });
  fn.hidden = (b = true) => derive({ hidden: b });
  fn.deprecated = (b = true) => derive({ deprecated: b });
  fn.experimental = (b = true) => derive({ experimental: b });
  fn.required = (b = true) => derive({ required: b });
  fn.computed = () => derive({ computed: true });
  fn.volatile = () => derive({ volatile: true });
  fn.extra = (k, v) => derive({ [k]: v });
  fn.comment = (c) => derive({ description: c });
  fn.set = (k, sub) => {
    const nextDict = { ...(fn.dict || {}), [k]: sub };
    return derive({}, { dict: nextDict });
  };
  fn.toJSON = () => ({ type: fn.type, meta: fn.meta });

  return fn;
}

export function Schema(raw, _opts) {
  if (typeof raw === 'function' && raw.type) return raw;
  return makeSchema('any', { meta: {} });
}

Schema.object = (dict = {}) => makeSchema('object', { dict });
Schema.string = () => makeSchema('string');
Schema.number = () => makeSchema('number');
Schema.natural = () => makeSchema('number', { meta: { min: 0, step: 1 } });
Schema.percent = () => makeSchema('number', { meta: { min: 0, max: 1 } });
Schema.boolean = () => makeSchema('boolean');
Schema.array = (inner) => makeSchema('array', { inner });
Schema.dict = (inner, _keySchema) => makeSchema('dict', { inner });
Schema.union = (list = []) => makeSchema('union', { list });
Schema.const = (value) => makeSchema('const', { value, meta: { default: value } });
Schema.any = () => makeSchema('any');
Schema.never = () => makeSchema('never');
Schema.tuple = (list = []) => makeSchema('tuple', { list });
Schema.intersect = (list = []) => makeSchema('intersect', { list });
Schema.transform = (inner, transform) => makeSchema('transform', { inner, transform });
Schema.path = () => makeSchema('string', { meta: { role: 'path' } });
Schema.is = (value) => makeSchema('is', { value });
Schema.from = (val) => (typeof val === 'function' && val.type ? val : makeSchema('any'));

export const z = Schema;
export default Schema;
