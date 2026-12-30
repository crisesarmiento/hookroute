// OpenCode V2 server plugin entry.
//
// `@opencode/plugin` resolves to the SDK copy the OpenCode host provides when
// it loads this directory; there is no npm install and no publish. Node tests
// import the worker (./worker.mjs) directly, because the SDK exists only
// inside the host.
import { Plugin } from '@opencode/plugin';
import { createWorker } from './worker.mjs';

export default Plugin.define({
  id: 'hookroute',
  async setup(ctx) {
    const worker = createWorker(ctx);
    await worker.start();
    // Unload aborts the event stream, cancels every pending settle, and kills
    // active CLI/git children; no new dispatch can start afterwards.
    return () => worker.stop();
  },
});
