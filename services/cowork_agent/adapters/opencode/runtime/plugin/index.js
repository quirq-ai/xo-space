// XO's OpenCode plugin: sends permission decisions to XO over the unix socket in XO_OPENCODE_SOCKET.
import net from "node:net";

const EVERY_TOOL = ["*"];     // blocked in review until XO's welcome names its list: no tool runs unreviewed
const EFFECTS = ["allow", "deny", "ask"];
const MAX_REMEMBERED_CALLS = 32;
const UNAVAILABLE = { effect: "deny", message: "XO policy unavailable" };
const HELLO_TIMEOUT_MS = 10_000;     // a bound only, past XO's own 5 s wait: a gate that never answers can't hold OpenCode's start

const isBlocked = (tool, blocked) => blocked.some((name) => (name.endsWith("*") ? tool.startsWith(name.slice(0, -1)) : tool === name));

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
    this.welcomed = null;
  }

  async open(path) {
    this.socket = path ? await connect(path, (message) => this.receive(message), () => this.lose()) : null;
  }

  get alive() {
    return this.socket !== null && !this.socket.destroyed;
  }

  send(message) {
    if (this.alive) this.socket.write(JSON.stringify(message) + "\n");
    return this.alive;
  }

  // XO's welcome: the events it reads and the tools it blocks; null when XO isn't there
  hello() {
    return new Promise((resolve) => {
      const timer = setTimeout(() => resolve(null), HELLO_TIMEOUT_MS);
      this.welcomed = (message) => {
        clearTimeout(timer);
        resolve(message);
      };
      if (!this.send({ op: "hello" })) this.welcomed(null);
    });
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
    else if (message.op === "welcome") this.welcomed?.(message);
    else Promise.resolve().then(() => this.handlers[message.op]?.(message)).catch(() => {});
  }

  answer({ id, effect, message }) {
    this.waiting.get(id)?.(EFFECTS.includes(effect) ? { effect, message } : UNAVAILABLE);
    this.waiting.delete(id);
  }

  lose() {
    for (const resolve of this.waiting.values()) resolve(UNAVAILABLE);
    this.waiting.clear();
    this.welcomed?.(null);
  }

  close() {
    this.socket?.end();
  }
}

async function mcpServers(ctx) {
  try {
    const servers = (await ctx.mcp.list()).data;
    return Array.isArray(servers) ? servers : [];
  } catch {
    return [];
  }
}

function remember(inputs, ev) {
  inputs.set(ev.id, { tool: ev.tool, input: ev.input });
  if (inputs.size > MAX_REMEMBERED_CALLS) inputs.delete(inputs.keys().next().value);
}

function guardTools(ctx, inputs, reviewed, blocked) {
  ctx.tool.hook("execute.before", async (ev) => {
    if (!reviewed) return;
    remember(inputs, ev);
    if (isBlocked(ev.tool, blocked)) throw new Error(`XO blocked ${ev.tool}`);
  });
}

function reviewCalls(ctx, gate, inputs) {
  ctx.permission.hook("evaluate", async (ev) => {
    const call = ev.source?.id;
    const { tool, input } = inputs.get(call) ?? {};
    const answer = await gate.evaluate({ session: ev.sessionID, call, action: ev.action, resources: ev.resources, tool, input });
    ev.effect = answer.effect;
    if (answer.message) ev.message = answer.message;
  });
}

function reportMcp(ctx, gate, required) {
  let last = Promise.resolve();
  let pending = required.length > 0;
  return () => {
    if (!pending) return;
    last = last.then(async () => {
      if (!pending) return;
      const servers = await mcpServers(ctx);
      gate.send({ op: "mcp", servers });
      pending = required.some(name => (servers.find(s => s?.name === name)?.status?.status ?? "pending") === "pending");
    });
  };
}

async function watchEvents(ctx, gate, welcome) {
  const listed = new Set(welcome?.events ?? []);
  const mcpChanged = reportMcp(ctx, gate, welcome?.required ?? []);
  try {
    const stream = ctx.event.subscribe(undefined);
    mcpChanged();
    for await (const { type, data } of stream) {
      if (type === "mcp.status.changed") mcpChanged();
      else if (listed.has(type)) {
        let properties = data;
        if ((type === "session.text.ended" || type === "session.reasoning.ended") && typeof data?.text === "string") {
          let length = 0;
          for (const _ of data.text) length++;
          properties = { sessionID: data.sessionID, length };
        }
        gate.send({ op: "event", type, properties });
      }
    }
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
    gate.handlers = { interrupt: ({ session }) => ctx.session.interrupt({ sessionID: session }) };
    await gate.open(process.env.XO_OPENCODE_SOCKET);
    const welcome = await gate.hello();
    guardTools(ctx, inputs, reviewed, welcome?.blocked ?? EVERY_TOOL);
    if (reviewed) reviewCalls(ctx, gate, inputs);
    watchEvents(ctx, gate, welcome);
  },
};
