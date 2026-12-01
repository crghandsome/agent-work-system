import Schema from './schemastery.js';

export class Service {
  constructor(ctx, name, immediate = false) {
    this.ctx = ctx;
    this.name = name;
    this.immediate = immediate;
    if (ctx && typeof ctx.set === 'function' && name) {
      ctx.set(name, this);
    }
  }
}

export class Context {
  constructor(options = {}) {
    this.options = options;
  }
}

export { Schema };
export default Context;
