#!/usr/bin/env python3
"""Local MODEL_PROXY_URL for google-cloud/claude-opus-5-5 dev runs without Vertex.

Serves the same model (Claude Opus 5.5) from a Claude subscription token instead of Vertex AI:
- POST /v1/messages and /v1/messages/count_tokens: Anthropic Messages, passed through to api.anthropic.com
  unchanged except for auth (the caller's MODEL_PROXY_KEY is replaced by the subscription token). Streams.
- POST /v1/chat/completions: minimal OpenAI shape for kit's readiness probe (non-streaming text only).
Like the evaluator's gateway, it answers 403 for any model other than the one it serves.
Usage: MODEL_PROXY_KEY=... OAT_TOKEN_FILE=~/.config/kit/claude-tokens/<login> python3 -I oat_proxy.py [port]
Logs one line per call (no prompt content) to stderr.
"""
import threading, http.client, json, os, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = os.environ["MODEL_PROXY_KEY"]
TOKEN = open(os.path.expanduser(os.environ["OAT_TOKEN_FILE"])).read().strip()
MODEL = os.environ.get("PROXY_MODEL", "claude-opus-5-5")
# ple 23 Dec: a run may ask for another upstream model by path prefix /m/<name>/ (relay.py 3rd arg, trial.yml input
# upstream_model). The harness still declares MODEL; the request's model is rewritten to <name> for that run only, so
# runs in flight on MODEL are untouched. Used for the cross-model dev table (rubric criterion 3), never for an entry.
ALT = set(filter(None, os.environ.get("PROXY_ALT_MODELS", "claude-haiku-5-5,claude-sonnet-5-5").split(",")))
UP = "api.anthropic.com"
HOP = {"connection", "keep-alive", "transfer-encoding", "content-length", "host", "x-api-key", "authorization",
       "proxy-connection", "te", "trailer", "upgrade", "accept-encoding"}


USAGE = os.environ.get("USAGE_LOG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "runs", "opus-proxy", "usage.jsonl"))


def usage_of(raw, streamed):
    """Token usage from an Anthropic response (SSE or JSON); {} if none. Reads only usage fields."""
    u = {}
    try:
        if streamed:
            for line in raw.split(b"\n"):
                if line.startswith(b"data: ") and b'"usage"' in line:
                    d = json.loads(line[6:])
                    for k, v in ((d.get("message") or {}).get("usage") or d.get("usage") or {}).items():
                        if isinstance(v, (int, float)):
                            u[k] = v
        else:
            for k, v in (json.loads(raw).get("usage") or {}).items():
                if isinstance(v, (int, float)):
                    u[k] = v
    except Exception:
        pass
    return u


# ple 18 Dec: spend gate (claude-on-the-mac's allowance for login second). ALLOWANCE file lines:
#   <start_epoch> <end_epoch> <usd_cap> [usd_per_hour]   (cap grows by usd_per_hour * hours since start)
# List-price USD of /v1/messages since start is summed from USAGE. When spend >= cap, a session not seen in the
# last 30 min gets 429; sessions already running finish. No ALLOWANCE file or no window covering now = no gate.
ALLOWANCE = os.path.join(os.path.dirname(USAGE), "allowance.txt")
PRICE = {"input_tokens": 5, "cache_creation_input_tokens": 6.25, "cache_read_input_tokens": 0.5, "output_tokens": 25}


def usd(u):
    return sum(PRICE.get(k, 0) * (v or 0) for k, v in (u or {}).items() if isinstance(v, (int, float))) / 1e6


def gate(session):
    """None if the call may go, else a reason string."""
    try:
        now = time.time()
        for line in open(ALLOWANCE):
            f = line.split("#")[0].split()
            if len(f) < 3 or not (float(f[0]) <= now < float(f[1])):
                continue
            start = float(f[0]); cap = float(f[2]) + (float(f[3]) if len(f) > 3 else 0) * (now - start) / 3600
            spent = 0.0; seen = False
            for l in open(USAGE):
                try:
                    r = json.loads(l)
                except ValueError:
                    continue
                if r.get("t", 0) >= start:
                    spent += usd(r.get("usage"))
                if session and r.get("session") == session and r.get("t", 0) >= now - 1800:
                    seen = True
            if spent >= cap and not seen:
                return f"allowance reached: {spent:.1f} of {cap:.1f} USD since {time.strftime('%d %b %H:%M', time.gmtime(start))} UTC ({ALLOWANCE})"
            return None
    except FileNotFoundError:
        return None
    except Exception as e:
        log("gate error", e)
    return None


def record(path, status, req, hdrs, u, secs):
    try:
        with open(USAGE, "a") as f:
            f.write(json.dumps({"t": round(time.time(), 1), "path": path, "status": status,
                                "effort": (req.get("output_config") or {}).get("effort"), "model": req.get("model"),
                                "session": hdrs.get("x-claude-code-session-id") or hdrs.get("X-Claude-Code-Session-Id"),
                                "usage": u, "secs": round(secs, 1)}) + "\n")
    except Exception:
        pass


def log(*a):
    print(time.strftime("%H:%M:%S", time.gmtime()), *a, file=sys.stderr, flush=True)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def authed(self):
        k = self.headers.get("x-api-key") or (self.headers.get("authorization") or "").removeprefix("Bearer ").strip()
        return k == KEY

    def send_json(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def alt(self):
        """Strips a /m/<name> prefix from self.path; returns <name>, "" for none, or None if not allowed."""
        if not self.path.startswith("/m/"):
            return ""
        seg = self.path.split("/", 3)
        self.path = "/" + (seg[3] if len(seg) > 3 else "")
        return seg[2] if seg[2] in ALT else None

    def do_GET(self):
        self.alt()
        if self.path.rstrip("/").endswith("/models"):
            return self.send_json(200, {"object": "list", "data": [{"id": MODEL, "object": "model"}]})
        self.send_json(404, {"error": "not found"})

    def do_POST(self):
        t0 = time.time()
        if not self.authed():
            return self.send_json(401, {"error": {"type": "authentication_error", "message": "bad key"}})
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        try:
            req = json.loads(body or b"{}")
        except ValueError:
            return self.send_json(400, {"error": {"type": "invalid_request_error", "message": "bad json"}})
        model = req.get("model", "")
        alt = self.alt()
        if model != MODEL or alt is None:
            log("403 model", model, alt)
            return self.send_json(403, {"error": {"type": "permission_error", "message": f"key serves {MODEL} only"}})
        if alt:
            req["model"] = model = alt
            body = json.dumps(req).encode()
        path = self.path.split("?")[0].rstrip("/")
        if path.endswith("/chat/completions"):
            return self.chat(req, t0)
        if not path.endswith("/messages") and not path.endswith("/messages/count_tokens"):
            return self.send_json(404, {"error": "not found"})
        if path.endswith("/messages"):
            why = gate(self.headers.get("x-claude-code-session-id"))
            if why:
                log("429", why)
                return self.send_json(429, {"error": {"type": "rate_limit_error", "message": why}})
        hdr = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        beta = [b for b in (hdr.pop("anthropic-beta", None) or hdr.pop("Anthropic-Beta", None) or "").split(",") if b]
        hdr["anthropic-beta"] = ",".join(dict.fromkeys(beta + ["oauth-2025-04-20"]))
        hdr["authorization"] = "Bearer " + TOKEN
        hdr.setdefault("anthropic-version", "2023-06-01")
        hdr["content-length"] = str(len(body))
        c = http.client.HTTPSConnection(UP, timeout=900)
        keep = []; r = None
        try:
            c.request("POST", self.path, body, hdr)
            r = c.getresponse()
            self.send_response(r.status)
            for k, v in r.getheaders():
                if k.lower() not in HOP and k.lower() != "content-encoding":
                    self.send_header(k, v)
            self.end_headers()
            n = 0
            while True:
                chunk = r.read1(65536)
                if not chunk:
                    break
                n += len(chunk)
                if path.endswith("/messages"):
                    keep.append(chunk)
                self.wfile.write(chunk)
                self.wfile.flush()
            if path.endswith("/messages"):
                record(path, r.status, req, self.headers, usage_of(b"".join(keep), bool(req.get("stream"))), time.time() - t0)
            log(r.status, path, model, "stream" if req.get("stream") else "", f"{n}B", f"{time.time()-t0:.1f}s")
        except Exception as e:
            log("ERR", path, type(e).__name__, str(e)[:120])
            # ple 16 Dec: a stream cut by the client or upstream still carries the usage Anthropic counted up to the cut
            # (message_start prompt tokens, partial output); log it as status "ERR" so usage.jsonl ties to the harness total.
            if keep and path.endswith("/messages"):
                record(path, "ERR", req, self.headers, usage_of(b"".join(keep), bool(req.get("stream"))), time.time() - t0)
            try:
                self.send_json(502, {"error": {"type": "api_error", "message": "upstream failed"}})
            except Exception:
                pass
        finally:
            c.close()

    def chat(self, req, t0):
        sys_txt = "You are Claude Code, Anthropic's official CLI for Claude."
        msgs = []
        for m in req.get("messages", []):
            c = m.get("content")
            if isinstance(c, list):
                c = "".join(p.get("text", "") for p in c if p.get("type") == "text")
            if m.get("role") == "system":
                sys_txt += "\n" + (c or "")
            else:
                msgs.append({"role": m.get("role", "user"), "content": c or ""})
        out = {"model": MODEL, "max_tokens": req.get("max_completion_tokens") or req.get("max_tokens") or 1024,
               "system": sys_txt, "messages": msgs}
        b = json.dumps(out).encode()
        c = http.client.HTTPSConnection(UP, timeout=600)
        c.request("POST", "/v1/messages", b, {"authorization": "Bearer " + TOKEN, "anthropic-version": "2023-06-01",
                                               "anthropic-beta": "oauth-2025-04-20", "content-type": "application/json"})
        r = c.getresponse()
        d = json.loads(r.read() or b"{}")
        c.close()
        log(r.status, "/chat/completions", MODEL, f"{time.time()-t0:.1f}s")
        if r.status != 200:
            return self.send_json(r.status, {"error": d.get("error", d)})
        text = "".join(p.get("text", "") for p in d.get("content", []) if p.get("type") == "text")
        u = d.get("usage", {})
        self.send_json(200, {"id": d.get("id"), "object": "chat.completion", "model": MODEL,
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                          "finish_reason": "stop"}],
                             "usage": {"prompt_tokens": u.get("input_tokens", 0),
                                       "completion_tokens": u.get("output_tokens", 0)}})


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 4200
    log("oat_proxy on", port, "model", MODEL)
    # Bind loopback + docker bridge only (containers reach host.docker.internal=172.17.0.1), never 0.0.0.0. 18 Dec.
    addrs = [a for a in os.environ.get("BIND_ADDRS", "127.0.0.1,172.17.0.1").split(",") if a]
    servers = [ThreadingHTTPServer((a, port), H) for a in addrs]
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    servers[0].serve_forever()
