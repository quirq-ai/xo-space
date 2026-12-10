"""A scripted OpenAI-compatible model: each request's last user text says what it does, and every request is logged."""
# Lines of that text: CALL <tool> <json>, CALLS <json [[tool, args], ...]> (one parallel step), TEXT <words>, SLOWTEXT <seconds to stream it>.
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT, LOG = int(sys.argv[1]), sys.argv[2]
USAGE = {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200}


def text_of(content):
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content if isinstance(content, str) else ""


def plan(messages):
    last = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    calls, final, slow = [], "done", 0.0
    for line in (text_of(messages[last].get("content")) if last >= 0 else "").splitlines():
        line = line.strip()
        if line.startswith("CALLS "):
            calls.append(("__multi__", line[6:]))
        elif line.startswith("CALL "):
            _, tool, args = line.split(" ", 2)
            calls.append((tool, args))
        elif line.startswith("TEXT "):
            final = line[5:]
        elif line.startswith("SLOWTEXT "):
            slow = float(line[9:])
    steps = sum(1 for m in messages[last + 1:] if m.get("role") == "assistant")
    if steps < len(calls):
        return {"call": calls[steps], "n": steps, "slow": slow}
    results = [text_of(m.get("content")) for m in messages[last + 1:] if m.get("role") == "tool"]
    return {"text": final + (" | last tool: " + results[-1][:300].replace("\n", " ") if results else ""), "slow": slow}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        listed = self.path.rstrip("/") == "/v1/models"
        body = json.dumps({"object": "list", "data": [{"id": "m1", "object": "model"}]} if listed else {"error": "nope"}).encode()
        self.send_response(200 if listed else 404)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def answer_ping(self):
        # XO's connect-time test sends no stream flag and wants one tool call back
        message = {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_0", "type": "function", "function": {"name": "ping", "arguments": "{}"}}]}
        data = json.dumps({"id": "c0", "object": "chat.completion", "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}]}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        with open(LOG, "a") as log:
            log.write(json.dumps({"path": self.path, "headers": dict(self.headers), "body": body}) + "\n")
        if not body.get("stream"):
            return self.answer_ping()
        step = plan(body.get("messages", []))
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("connection", "close")
        self.end_headers()

        def send(obj):
            self.wfile.write(b"data: " + json.dumps(obj).encode() + b"\n\n")
            self.wfile.flush()

        def chunk(delta, finish=None):
            send({"id": "c1", "object": "chat.completion.chunk", "created": int(time.time()), "model": body.get("model"),
                  "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})

        try:
            chunk({"role": "assistant", "content": ""})
            if "call" in step:
                tool, args = step["call"]
                group = json.loads(args) if tool == "__multi__" else [[tool, args]]
                for k, (name, arguments) in enumerate(group):
                    arguments = arguments if isinstance(arguments, str) else json.dumps(arguments)
                    chunk({"tool_calls": [{"index": k, "id": f"call_{step['n']}_{k}", "type": "function",
                                           "function": {"name": name, "arguments": ""}}]})
                    pieces = [arguments[i:i + 20] for i in range(0, len(arguments), 20)]
                    for piece in pieces:
                        chunk({"tool_calls": [{"index": k, "function": {"arguments": piece}}]})
                        time.sleep(step["slow"] / len(pieces))
                chunk({}, "tool_calls")
            else:
                words = step["text"].split(" ")
                for i, word in enumerate(words):
                    chunk({"content": word if i == 0 else " " + word})
                    time.sleep(step["slow"] / len(words))
                chunk({}, "stop")
            send({"id": "c1", "object": "chat.completion.chunk", "choices": [], "usage": USAGE})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
