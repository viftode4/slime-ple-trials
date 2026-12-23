#!/usr/bin/env python3
"""OpenAI-compatible /v1/chat/completions endpoint that answers with `claude -p` (Claude Opus 5.5, default effort).

Local dev judge for PLE rubric/checks-judge tasks when we have no Vertex project: the leaderboard judges with
Claude Opus 5.5 at its standard default effort, which this approximates via our Claude subscription.
Usage: JUDGE_API_KEY=... python3 judge_shim.py [port]   (binds 127.0.0.1 + docker0 172.17.0.1; BIND_ADDRS to change)
Logs one line per call (no prompt content) to stderr.
"""
import base64, json, os, subprocess, sys, tempfile, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = os.environ["JUDGE_API_KEY"]
MODEL = os.environ.get("JUDGE_CLAUDE_MODEL", "claude-opus-5-5")
SEM = threading.Semaphore(int(os.environ.get("JUDGE_PARALLEL", "3")))


def blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    out = []
    for part in content or []:
        if part.get("type") == "text":
            out.append({"type": "text", "text": part.get("text", "")})
        elif part.get("type") == "image_url":
            url = (part.get("image_url") or {}).get("url", "")
            if url.startswith("data:"):
                head, data = url.split(",", 1)
                mime = head[5:].split(";")[0]
                out.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}})
    return out


def ask(messages):
    system = "\n\n".join(m["content"] if isinstance(m["content"], str) else
                         "\n".join(b.get("text", "") for b in m["content"] if b.get("type") == "text")
                         for m in messages if m.get("role") == "system")
    content = []
    for m in messages:
        if m.get("role") == "system":
            continue
        if m.get("role") == "assistant":
            content.append({"type": "text", "text": "[previous assistant turn]\n" + str(m.get("content"))})
        else:
            content.extend(blocks(m.get("content")))
    line = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
    with tempfile.TemporaryDirectory() as d:
        argv = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--model", MODEL, "--tools", "", "--strict-mcp-config", "--setting-sources", "",
                "--no-session-persistence"]
        if system:
            argv += ["--system-prompt", system]
        env = {**os.environ, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        for attempt in range(3):
            p = subprocess.run(argv, input=line.encode(), capture_output=True, cwd=d, env=env, timeout=1800)
            result, usage = None, {}
            for raw in p.stdout.decode("utf-8", "replace").splitlines():
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue
                if ev.get("type") == "result":
                    result, usage = ev, ev.get("usage") or {}
            if result and not result.get("is_error") and isinstance(result.get("result"), str):
                return result["result"], usage
            time.sleep(10 * (attempt + 1))
        raise RuntimeError(f"claude failed: {p.returncode} {p.stderr.decode()[-500:]} {json.dumps(result)[:500]}")


class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            return self._send(200, {"object": "list", "data": [{"id": MODEL, "object": "model"}]})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.headers.get("Authorization", "") != f"Bearer {KEY}":
            return self._send(401, {"error": {"message": "bad key"}})
        if not self.path.rstrip("/").endswith("/chat/completions"):
            return self._send(404, {"error": {"message": "only /v1/chat/completions"}})
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        t0 = time.time()
        trickle = bool(os.environ.get("JUDGE_TRICKLE"))
        if trickle:
            # behind a tunnel whose edge drops a reply with no first byte after ~100 s: send the status now, then a space
            # every 15 s (JSON allows leading whitespace) until the answer is ready. HTTP/1.0: the close ends the body.
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            out = {}
            def work():
                try:
                    with SEM:
                        out["r"] = ask(req.get("messages", []))
                except Exception as exc:  # noqa: BLE001
                    out["e"] = exc
            th = threading.Thread(target=work, daemon=True); th.start()
            while th.is_alive():
                th.join(15)
                if th.is_alive():
                    try:
                        self.wfile.write(b" "); self.wfile.flush()
                    except Exception:
                        pass
            if "e" in out:
                print(f"{time.strftime('%H:%M:%S')} ERROR {out['e']}", file=sys.stderr, flush=True)
                self.wfile.write(json.dumps({"error": {"message": str(out["e"])[:1000]}}).encode())
                return
            text, usage = out["r"]
        else:
          try:
            with SEM:
                text, usage = ask(req.get("messages", []))
          except Exception as exc:  # noqa: BLE001
            print(f"{time.strftime('%H:%M:%S')} ERROR {exc}", file=sys.stderr, flush=True)
            return self._send(500, {"error": {"message": str(exc)[:1000]}})
        inp = usage.get("input_tokens", 0) + usage.get("cache_read_input_tokens", 0) + usage.get("cache_creation_input_tokens", 0)
        print(f"{time.strftime('%H:%M:%S')} ok model={req.get('model')} in={inp} out={usage.get('output_tokens', 0)}"
              f" {time.time() - t0:.0f}s", file=sys.stderr, flush=True)
        reply = {
            "id": "chatcmpl-" + uuid.uuid4().hex, "object": "chat.completion", "created": int(time.time()),
            "model": req.get("model") or MODEL,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": inp, "completion_tokens": usage.get("output_tokens", 0),
                      "total_tokens": inp + usage.get("output_tokens", 0)},
        }
        if trickle:
            self.wfile.write(json.dumps(reply).encode())
        else:
            self._send(200, reply)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 4100
    # Bind loopback + docker bridge only (containers reach host.docker.internal=172.17.0.1), never 0.0.0.0. 18 Dec.
    addrs = [a for a in os.environ.get("BIND_ADDRS", "127.0.0.1,172.17.0.1").split(",") if a]
    servers = [ThreadingHTTPServer((a, port), H) for a in addrs]
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    servers[0].serve_forever()
