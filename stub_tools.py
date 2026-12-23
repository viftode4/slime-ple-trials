# Anthropic Messages stub that drives the harness through N task-tool calls and then stops.
# No model: it measures the per-call time of the harness -> relay -> container path on this host.
# Alternates write_file (5 KB) and shell (`python3 -c 'print(1)'`), then ends the turn.
import json, sys, uuid
from urllib.parse import urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

N = int(sys.argv[2]) if len(sys.argv) > 2 else 40


def tool_results(messages):
  return sum(1 for m in messages if m.get("role") == "user" and isinstance(m.get("content"), list)
             for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_result")


def pick(req):
  tools = {t.get("name", "") for t in req.get("tools") or []}
  shell = next((t for t in tools if t.endswith("__shell")), None)
  write = next((t for t in tools if t.endswith("__write_file")), None)
  if not (shell and write):
    return None
  k = tool_results(req.get("messages") or [])
  if k >= N:
    return None
  if k % 2 == 0:
    return write, {"path": f"/filesystem/stub_{k}.txt", "content": "x" * 5000 + "\n"}
  return shell, {"command": "python3 -c 'print(1)'", "timeout_sec": 60}


class H(BaseHTTPRequestHandler):
  def log_message(self, *a):
    pass

  def send(self, code, body, ctype="application/json"):
    self.send_response(code); self.send_header("Content-Type", ctype)
    self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

  def do_GET(self):
    self.send(200, json.dumps({"data": []}).encode())

  def do_POST(self):
    n = int(self.headers.get("Content-Length") or 0)
    req = json.loads(self.rfile.read(n) or b"{}")
    path = urlsplit(self.path).path.rstrip("/")   # Claude Code posts /v1/messages?beta=true
    if path.endswith("/count_tokens"):
      return self.send(200, json.dumps({"input_tokens": 1}).encode())
    if not path.endswith("/messages"):   # OpenAI-style probe
      return self.send(200, json.dumps({"id": "stub", "object": "chat.completion", "model": req.get("model", ""),
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "OK"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}).encode())
    p = pick(req)
    mid = "msg_" + uuid.uuid4().hex[:20]
    usage = {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    if p:
      block = {"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex[:20], "name": p[0], "input": {}}
      stop, delta = "tool_use", {"type": "input_json_delta", "partial_json": json.dumps(p[1])}
      full = dict(block, input=p[1])
    else:
      block = {"type": "text", "text": ""}
      stop, delta = "end_turn", {"type": "text_delta", "text": "Done. REVIEW: NO CHANGE"}
      full = {"type": "text", "text": delta["text"]}
    print("call", self.path, "tool" if p else "end", tool_results(req.get("messages") or []), flush=True)
    if not req.get("stream"):
      return self.send(200, json.dumps({"id": mid, "type": "message", "role": "assistant", "model": req.get("model", ""),
        "content": [full], "stop_reason": stop, "stop_sequence": None, "usage": usage}).encode())
    ev = [("message_start", {"type": "message_start", "message": {"id": mid, "type": "message", "role": "assistant",
            "model": req.get("model", ""), "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}}),
          ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": block}),
          ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta}),
          ("content_block_stop", {"type": "content_block_stop", "index": 0}),
          ("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
            "usage": {"output_tokens": 1}}),
          ("message_stop", {"type": "message_stop"})]
    body = "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in ev).encode()
    self.send(200, body, "text/event-stream")


ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1])), H).serve_forever()
