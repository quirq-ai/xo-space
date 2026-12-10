// XO's OpenCode plugin: sends permission decisions to XO over the unix socket in XO_OPENCODE_SOCKET.
import fs from "node:fs";
import net from "node:net";

// Keep in step with permissions.CODE_MODE_BUILTINS (a test checks it)
export const CODE_MODE_BUILTINS = ["automation_*", "opencode_session_move", "opencode_worktree_*", "generate_image",
  "generate_video", "classify"];
const EFFECTS = ["allow", "deny", "ask"];
const MAX_REMEMBERED_CALLS = 64;
const VERSION = JSON.parse(fs.readFileSync(new URL("./package.json", import.meta.url), "utf8")).version;
const UNAVAILABLE = { effect: "deny", message: "XO policy unavailable" };

const isBuiltin = (tool) => CODE_MODE_BUILTINS.some((name) => (name.endsWith("*") ? tool.startsWith(name.slice(0, -1)) : tool === name));

function parse(line, onMessage) {
  try {
    onMessage(JSON.parse(line));
  } catch {
    // a line XO can't have sent; drop it
  }
}

function connect(path, onMessage, onClose) {
  return new Promise((resolve) => {
    const socket = net.createConnection(path);
    let pending = "";
    socket.setEncoding("utf8");
    socket.on("data", (chunk) => {
      const lines = chunk.split("\n");
      pending += lines.shift();
      while (lines.length) {
        if (pending) parse(pending, onMessage);
        pending = lines.shift();
      }
    });
    socket.once("connect", () => resolve(socket));
    socket.on("error", () => resolve(null));
    socket.on("close", onClose);
  });
}

class Gate {
  constructor() {
    this.socket = null;
    this.waiting = new Map();
    this.counter = 0;
    this.handlers = {};
  }

  async open(path) {
    this.socket = path ? await connect(path, (message) => this.receive(message), () => this.lose()) : null;
    return this.socket !== null;
  }

  get alive() {
    return this.socket !== null && !this.socket.destroyed;
  }

  send(message) {
    if (this.alive) this.socket.write(JSON.stringify(message) + "\n");
    return this.alive;
  }

  evaluate(fields) {
    const id = ++this.counter;
    return new Promise((resolve) => {
      this.waiting.set(id, resolve);
      if (!this.send({ op: "evaluate", id, ...fields })) this.lose();
    });
  }

  receive(message) {
    if (message.op === "answer") this.answer(message);
    else Promise.resolve().then(() => this.handlers[message.op]?.(message)).catch(() => {});
  }

  answer({ id, effect, message }) {
    this.waiting.get(id)?.(EFFECTS.includes(effect) ? { effect, message } : UNAVAILABLE);
    this.waiting.delete(id);
  }

  lose() {
    for (const resolve of this.waiting.values()) resolve(UNAVAILABLE);
    this.waiting.clear();
  }

  close() {
    this.socket?.end();
  }
}

async function mcpServers(ctx) {
  try {
    return (await ctx.mcp.list()).data ?? [];
  } catch {
    return [];
  }
}

function remember(inputs, ev) {
  inputs.set(ev.id, { tool: ev.tool, input: ev.input });
  if (inputs.size > MAX_REMEMBERED_CALLS) inputs.delete(inputs.keys().next().value);
}

function guardTools(ctx, inputs, reviewed) {
  ctx.tool.hook("execute.before", async (ev) => {
    if (!reviewed) return;
    remember(inputs, ev);
    if (isBuiltin(ev.tool)) throw new Error(`XO blocked ${ev.tool}`);
  });
}

function reviewCalls(ctx, gate, inputs) {
  ctx.permission.hook("evaluate", async (ev) => {
    const call = ev.source?.id;
    const { tool, input } = inputs.get(call) ?? {};
    inputs.delete(call);
    const answer = await gate.evaluate({ session: ev.sessionID, call, action: ev.action, resources: ev.resources, tool, input, effect: ev.effect });
    ev.effect = answer.effect;
    if (answer.message) ev.message = answer.message;
  });
}

function forward(gate, { type, data }) {
  const call = data?.source?.id;
  if (type === "permission.asked") gate.send({ op: "asked", call, required: Boolean(data?.metadata?.required) });
  else gate.send({ op: "event", type, properties: data });
}

async function watchEvents(ctx, gate) {
  try {
    for await (const event of ctx.event.subscribe(undefined)) forward(gate, event);
  } catch {
    // a failed stream is treated as an ended one: XO is told the plugin is gone
  } finally {
    gate.send({ op: "gate_unloaded" });
    gate.close();
  }
}

export default {
  id: "xo",
  async setup(ctx) {
    const gate = new Gate();
    const reviewed = process.env.XO_OPENCODE_REVIEW === "1";
    const inputs = new Map();
    gate.handlers = {
      interrupt: ({ session }) => ctx.session.interrupt({ sessionID: session }),
      mcp_status: async () => gate.send({ op: "mcp", servers: await mcpServers(ctx) }),
    };
    await gate.open(process.env.XO_OPENCODE_SOCKET);
    gate.send({ op: "hello", version: VERSION, mcp: await mcpServers(ctx) });
    guardTools(ctx, inputs, reviewed);
    if (reviewed) reviewCalls(ctx, gate, inputs);
    watchEvents(ctx, gate);
  },
};
