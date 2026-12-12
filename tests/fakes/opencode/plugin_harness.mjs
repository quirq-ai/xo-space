// Loads XO's OpenCode plugin with a stub ctx; JSON commands on stdin, JSON results on stdout.
import readline from "node:readline";
import { pathToFileURL } from "node:url";

if (process.env.XO_HARNESS_FAST_TIMERS) {
  const real = globalThis.setTimeout;
  globalThis.setTimeout = (fn, ms, ...args) => real(fn, Math.min(ms ?? 0, 50), ...args);     // a plugin's bounds run out at once
}
const module = await import(pathToFileURL(process.argv[2]).href);
const plugin = module.default;
const hooks = {};
const events = [];
let wake = null;
const out = (value) => process.stdout.write(JSON.stringify(value) + "\n");

const stream = {
  [Symbol.asyncIterator]: () => ({
    next: async () => {
      while (!events.length) await new Promise((resolve) => (wake = resolve));
      const event = events.shift();
      return event === null ? { done: true } : { value: event, done: false };
    },
  }),
};
const push = (event) => { events.push(event); wake?.(); };

let listings = 0;
const ctx = {
  permission: { hook: (name, fn) => (hooks[name] = fn) },
  tool: { hook: (name, fn) => (hooks[name] = fn) },
  event: { subscribe: () => stream },
  mcp: { list: async () => (++listings, { location: { directory: "/w" }, data: [{ name: "xo_comms", status: { status: "connected" } }] }) },
  session: { interrupt: async (args) => { out({ interrupted: args }); if (args.sessionID === "bad") throw new Error("no such session"); } },
};
await plugin.setup(ctx);
out({ ready: true, id: plugin.id, hooked: Object.keys(hooks) });

const commands = {
  listings: () => listings,
  evaluate: async (ev) => { await hooks.evaluate(ev); return ev; },
  before: async (ev) => hooks["execute.before"](ev).then(() => "ok", (error) => String(error.message)),
  event: async (event) => push(event),
  end: async () => push(null),
};
for await (const line of readline.createInterface({ input: process.stdin })) {
  const { cmd, arg } = JSON.parse(line);
  out({ cmd, result: (await commands[cmd](arg)) ?? null });
}
