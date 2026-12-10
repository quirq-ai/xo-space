// Loads XO's OpenCode plugin with a stub ctx; JSON commands on stdin, JSON results on stdout.
import readline from "node:readline";
import { pathToFileURL } from "node:url";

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

const ctx = {
  version: "2.5.1",
  permission: { hook: (name, fn) => (hooks[name] = fn) },
  tool: { hook: (name, fn) => (hooks[name] = fn) },
  event: { subscribe: () => stream },
  mcp: { list: async () => ({ xo_comms: { status: "connected" } }) },
  session: { interrupt: async (args) => out({ interrupted: args }) },
};
await plugin.setup(ctx);
out({ ready: true, id: plugin.id, builtins: module.CODE_MODE_BUILTINS, hooked: Object.keys(hooks) });

const commands = {
  evaluate: async (ev) => { await hooks.evaluate(ev); return ev; },
  before: async (ev) => hooks["execute.before"](ev).then(() => "ok", (error) => String(error.message)),
  event: async (event) => push(event),
  end: async () => push(null),
};
for await (const line of readline.createInterface({ input: process.stdin })) {
  const { cmd, arg } = JSON.parse(line);
  out({ cmd, result: (await commands[cmd](arg)) ?? null });
}
