#!/usr/bin/env python3
"""UI 重构开发预览服务器：静态文件走源码树，其余全部反代到线上 app。
用法：python3 tools/ui_dev_server.py 8789
"""
import http.server
import os
import socketserver
import urllib.error
import urllib.request

# R5-D-18：镜像仓库布局是 `app/static`，旧布局是 `fpk/app/static`；按候选路径探测，
# 否则预览服务器永远不提供源码静态文件、全部回落到线上 8788。
_HERE = os.path.dirname(os.path.abspath(__file__))
_CANDS = [os.path.join(_HERE, "..", "app", "static"),
          os.path.join(_HERE, "..", "fpk", "app", "static")]
STATIC = next((os.path.abspath(p) for p in _CANDS if os.path.isdir(p)),
              os.path.abspath(_CANDS[0]))
UPSTREAM = "http://127.0.0.1:8788"
PORT = int(os.environ.get("UI_DEV_PORT", "8789"))

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailers", "transfer-encoding", "upgrade", "content-length",
       "content-encoding", "host"}


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _proxy(self, method):
        url = UPSTREAM + self.path
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else None
        req = urllib.request.Request(url, data=body, method=method)
        for k, v in self.headers.items():
            if k.lower() not in HOP:
                req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                data = r.read()
                self.send_response(r.status)
                for k, v in r.headers.items():
                    if k.lower() not in HOP:
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if method != "HEAD":
                    self.wfile.write(data)
        except urllib.error.HTTPError as e:
            data = e.read()
            self.send_response(e.code)
            for k, v in e.headers.items():
                if k.lower() not in HOP:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            msg = ("upstream error: %s" % e).encode()
            self.send_response(502)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)

    def _static(self):
        rel = self.path.split("?", 1)[0]
        if rel.startswith("/static/"):
            rel = rel[len("/static/"):]
        else:
            rel = rel.lstrip("/")
        p = os.path.abspath(os.path.join(STATIC, rel))
        if not p.startswith(STATIC) or not os.path.isfile(p):
            return False
        ctype = {
            ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8", ".json": "application/json",
            ".png": "image/png", ".svg": "image/svg+xml", ".ico": "image/x-icon",
        }.get(os.path.splitext(p)[1], "application/octet-stream")
        data = open(p, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        return True

    def do_GET(self):
        if self.path.split("?", 1)[0] in ("/", "/index.html"):
            self.path = "/index.html"
        if self._static():
            return
        self._proxy("GET")

    def do_HEAD(self):
        if self._static():
            return
        self._proxy("HEAD")

    def do_POST(self):
        self._proxy("POST")

    def do_PUT(self):
        self._proxy("PUT")

    def do_DELETE(self):
        self._proxy("DELETE")


class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    print("static=%s upstream=%s port=%d" % (STATIC, UPSTREAM, PORT), flush=True)
    S(("127.0.0.1", PORT), H).serve_forever()
