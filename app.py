# app.py — serveur local stdlib : API + SSE + fichiers statiques
import base64
import hmac
import json
import mimetypes
import os
import sys
import time
import urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

# python embarqué : le _pth isole sys.path, on ajoute le dossier du projet
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sniper import SniperEngine

ROOT = Path(__file__).parent
STATIC = ROOT / "static"

# hébergement : tout se pilote par l'environnement, les défauts restent locaux
HOST = os.environ.get("ACLIB_HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT") or os.environ.get("ACLIB_PORT") or "8000")
DB_PATH = os.environ.get("ACLIB_DB") or str(ROOT / "data" / "deals.db")
AUTH_USER = os.environ.get("ACLIB_USER", "")
AUTH_PASS = os.environ.get("ACLIB_PASS", "")
AUTH_ON = bool(AUTH_USER and AUTH_PASS)

engine = SniperEngine(DB_PATH)

CATEGORIES = [
    {"id": "", "label": "Toutes catégories"},
    {"id": "1904", "label": "Femmes"},
    {"id": "2050", "label": "Hommes"},
    {"id": "1198", "label": "Enfants"},
    {"id": "1910", "label": "Maison"},
    {"id": "1911", "label": "Électronique"},
    {"id": "1912", "label": "Loisirs"},
]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def handle(self):
        # le client SSE qui ferme brutalement ne doit pas cracher de traceback
        try:
            super().handle()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            pass

    # ---------- auth ----------
    def _auth_ok(self):
        if not AUTH_ON:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(header[6:].strip()).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return False
        user, sep, password = raw.partition(":")
        if not sep:
            return False
        return (hmac.compare_digest(user, AUTH_USER)
                and hmac.compare_digest(password, AUTH_PASS))

    def _unauthorized(self):
        body = b"auth required"
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="aclib", charset="UTF-8"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    # ---------- helpers ----------
    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path):
        try:
            target = path.resolve()
            target.relative_to(STATIC.resolve())
        except (ValueError, OSError):
            return self._json({"error": "forbidden"}, 403)
        if not target.is_file():
            return self._json({"error": "not found"}, 404)
        data = target.read_bytes()
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/json", "application/javascript"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _chunk(self, text):
        payload = text.encode("utf-8")
        self.wfile.write(("%X\r\n" % len(payload)).encode() + payload + b"\r\n")
        self.wfile.flush()

    def _body_json(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return None

    # ---------- GET ----------
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        # health check public : Render / uptime robots / Caddy restent verts
        if u.path == "/api/health":
            return self._json({"ok": True})
        if not self._auth_ok():
            return self._unauthorized()
        p = u.path
        if p == "/":
            return self._file(STATIC / "index.html")
        if p.startswith("/static/"):
            return self._file(STATIC / p[len("/static/"):])
        if p == "/api/categories":
            return self._json(CATEGORIES)
        if p == "/api/state":
            return self._json(engine.state())
        if p == "/api/listings":
            q = urllib.parse.parse_qs(u.query)
            try:
                limit = int(q.get("limit", ["200"])[0])
            except ValueError:
                limit = 200
            return self._json(engine.listings(limit))
        if p == "/api/deals":
            q = urllib.parse.parse_qs(u.query)
            try:
                limit = int(q.get("limit", ["100"])[0])
            except ValueError:
                limit = 100
            section = q.get("section", ["live"])[0]
            if section not in ("live", "old"):
                section = "live"
            return self._json(engine.deals(limit, section))
        if p == "/api/diag":
            return self._json(engine.diagnose())
        if p == "/api/stream":
            return self._stream()
        return self._json({"error": "not found"}, 404)

    # ---------- POST ----------
    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if not self._auth_ok():
            return self._unauthorized()
        if u.path == "/api/start":
            cfg = self._body_json()
            if cfg is None:
                return self._json({"error": "bad json"}, 400)
            engine.start(cfg)
            return self._json(engine.state())
        if u.path == "/api/stop":
            engine.stop()
            return self._json(engine.state())
        return self._json({"error": "not found"}, 404)

    # ---------- SSE ----------
    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        last_listing = engine.latest_seq()
        last_deal = engine.latest_deal_seq()
        try:
            while True:
                for d in engine.listings_since(last_listing):
                    last_listing = d["seq"]
                    self._chunk(
                        "event: listing\ndata: %s\n\n" % json.dumps(d, ensure_ascii=False)
                    )
                for d in engine.deals_since(last_deal):
                    last_deal = d["seq"]
                    self._chunk(
                        "event: deal\ndata: %s\n\n" % json.dumps(d, ensure_ascii=False)
                    )
                self._chunk(
                    "event: state\ndata: %s\n\n" % json.dumps(engine.state(), ensure_ascii=False)
                )
                time.sleep(1.5)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    shown = "127.0.0.1" if HOST in ("0.0.0.0", "::") else HOST
    print("Vinted Bench -> http://%s:%d" % (shown, PORT))
    print("db -> %s" % DB_PATH)
    print("auth -> %s" % ("on" if AUTH_ON else "off"))
    if engine.autostart():
        print("chasse -> autostart")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        engine.stop()
        server.server_close()


if __name__ == "__main__":
    main()
