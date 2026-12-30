import test from 'node:test';
import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { setTimeout as delay } from 'node:timers/promises';
import { EVENT_TYPES } from './worker.mjs';

// The real `@opencode/plugin` SDK exists only inside the OpenCode host. Stub
// it for this file so Node can import the actual entry and exercise setup and
// cleanup; the in-host load stays the live evidence gate.
const SDK_STUB = 'data:text/javascript,export const Plugin = { define: (plugin) => plugin };';
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === '@opencode/plugin') return { url: SDK_STUB, shortCircuit: true };
    return nextResolve(specifier, context);
  },
});

const { default: plugin } = await import('./main.mjs');

function pushableStream() {
  const events = [];
  let wake = null;
  return {
    async *[Symbol.asyncIterator]() {
      for (;;) {
        if (events.length) { yield events.shift(); continue; }
        await new Promise((resolve) => { wake = resolve; });
      }
    },
    push(event) { events.push(event); wake?.(); wake = null; },
  };
}

test('entry: Plugin.define shape; setup starts the worker and cleanup stops it', async (t) => {
  assert.equal(plugin.id, 'hookroute');
  assert.equal(typeof plugin.setup, 'function');
  assert.equal('server' in plugin, false); // V2 only, no V1 support needed
  const lookups = [];
  let subscribeOptions;
  let stream;
  const sessions = { ses_root: { id: 'ses_root', location: { directory: '/repo' } } };
  const ctx = {
    options: { hookroute_bin: new URL('../../bin/hookroute', import.meta.url).pathname, settle_ms: 0 },
    location: { directory: '/repo', project: { id: 'prj_example', directory: '/repo', canonical: '/repo' } },
    session: { async get({ sessionID }) { lookups.push(sessionID); return sessions[sessionID]; } },
    event: { subscribe(opts) { subscribeOptions = opts; stream = pushableStream(); return stream; } },
  };
  const lines = [];
  const original = console.log;
  console.log = (line) => { lines.push(String(line)); };
  let cleanup;
  try {
    cleanup = await plugin.setup(ctx);
    await delay(50);
  } finally {
    console.log = original;
  }
  t.after(() => cleanup?.());
  assert.equal(typeof cleanup, 'function');
  assert.deepEqual(subscribeOptions.types, [...EVENT_TYPES]);
  assert.ok(subscribeOptions.signal instanceof AbortSignal);
  assert.deepEqual(lines, ['hookroute: hookroute version probe succeeded']);
  await cleanup();
  assert.equal(subscribeOptions.signal.aborted, true);
  // After cleanup the worker ignores new events: no lookup, no child, and the
  // abort-induced stream end is not reported as an error.
  const lookupsBefore = lookups.length;
  stream.push({ type: 'session.execution.started', data: { sessionID: 'ses_root' }, created: 1 });
  await delay(30);
  assert.equal(lookups.length, lookupsBefore);
  assert.equal(lines.join('\n').includes('ERROR: event stream'), false);
});
