"""Forward HTTP requests from the task container to a remote model or judge endpoint, streaming the reply through.

Used by model=remote: the Claude login stays on the SLIME host (oat_proxy.py and judge_shim.py run there behind a
keyed tunnel); this relay only passes bytes, it holds no credential. The caller's key header goes through unchanged.
Usage: python3 -I relay.py PORT https://upstream.example   (binds BIND_ADDRS, default 127.0.0.1,172.17.0.1)
       python3 -I relay.py PORT @FILE:N   (upstream = line N of FILE, re-read per request: the free tunnel domain rotates)
"""
import http.client, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

SRC = sys.argv[2]
SUFFIX = sys.argv[3].rstrip("/") if len(sys.argv) > 3 else ""  # e.g. /m/claude-haiku-5-5: oat_proxy.py picks that upstream model


def upstream():
    if not SRC.startswith("@"):
        return urlsplit(SRC)
    f, n = SRC[1:].rsplit(":", 1)
    for _ in range(60):
        try:
            u = open(f).read().split()[int(n) - 1]
            if u.startswith("https://"):
                return urlsplit(u)
        except (OSError, IndexError):
            pass
        time.sleep(2)
    raise RuntimeError("no upstream url in " + f)
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "host", "content-length"}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def fwd(self, method):
        t0 = time.time()
        body = self.rfile.read(int(self.headers.get("content-length") or 0)) if method == "POST" else None
        hdr = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        # Cloudflare answers 403 "error code: 1010" to the Python-urllib agent the in-grader judge sends (probe run
        # 51377690229, 23 Dec): every runner judge call failed and lv/eor graded 0. Send our own agent instead.
        hdr = {k: v for k, v in hdr.items() if k.lower() != "user-agent"}; hdr["User-Agent"] = "slime-relay/1"
        if body is not None:
            hdr["content-length"] = str(len(body))
        sent = False
        for attempt in range(4):
            UP = upstream()
            c = http.client.HTTPSConnection(UP.hostname, UP.port or 443, timeout=900)
            try:
                hdr["host"] = UP.hostname
                c.request(method, (UP.path.rstrip("/") + SUFFIX + self.path), body, hdr)
                r = c.getresponse()
                if r.status in (404, 502, 503, 504, 530) and attempt < 3 and "json" not in (r.getheader("content-type") or ""):  # tunnel edge page (stale or rotating domain), nothing sent yet
                    r.read(); c.close(); time.sleep(15 * (attempt + 1)); continue
                self.send_response(r.status); sent = True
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
                    self.wfile.write(chunk)
                    self.wfile.flush()
                print(f"{time.strftime('%H:%M:%S')} {r.status} {method} {self.path} {n}B {time.time()-t0:.1f}s", flush=True)
                return
            except Exception as e:
                print(f"{time.strftime('%H:%M:%S')} ERR {method} {self.path} {type(e).__name__} {str(e)[:120]}", flush=True)
                if sent:
                    return
                if attempt == 3:
                    try:
                        self.send_response(502); self.end_headers()
                    except Exception:
                        pass
                    return
                time.sleep(15 * (attempt + 1))
            finally:
                c.close()

    def do_GET(self):
        self.fwd("GET")

    def do_POST(self):
        self.fwd("POST")


if __name__ == "__main__":
    port = int(sys.argv[1])
    addrs = [a for a in os.environ.get("BIND_ADDRS", "127.0.0.1,172.17.0.1").split(",") if a]
    servers = []
    for a in addrs:
        try:
            servers.append(ThreadingHTTPServer((a, port), H))
        except OSError as e:
            print("skip", a, e, flush=True)
    print("relay", port, "->", SRC if SRC.startswith("@") else SRC.split("//")[-1][:12] + "...", flush=True)
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    servers[0].serve_forever()
