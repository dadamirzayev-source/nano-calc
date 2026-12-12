#!/usr/bin/env python3
"""Сервер Nano-calc: хранит товары и цены, синхронизирует телефоны.
Только стандартная библиотека Python + SQLite. Слушает 127.0.0.1, наружу — через Caddy (HTTPS)."""
import hmac, json, os, re, sqlite3, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = os.environ.get("NANO_KEY", "")
DB = os.environ.get("NANO_DB", "/var/lib/nano-calc/nano.db")
HOST = os.environ.get("NANO_HOST", "127.0.0.1")
PORT = int(os.environ.get("NANO_PORT", "8091"))
CATS = {"nvr", "cam", "hdd", "psu", "hub", "modem"}
SKEYS = {"c5", "c6", "svc"}
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
LOCK = threading.Lock()
_last = [0]


def conn():
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def init():
    os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
    with conn() as c:
        c.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY, cat TEXT NOT NULL, n TEXT NOT NULL,
            p REAL NOT NULL, upd INTEGER NOT NULL, del INTEGER NOT NULL DEFAULT 0, srv INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS items_srv ON items(srv);
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v REAL NOT NULL, upd INTEGER NOT NULL, srv INTEGER NOT NULL);
        """)


def tick():
    t = int(time.time() * 1000)
    if t <= _last[0]:
        t = _last[0] + 1
    _last[0] = t
    return t


def num(v):
    try:
        f = float(v)
        return f if f >= 0 and f < 1e9 else None
    except (TypeError, ValueError):
        return None


def sync(body):
    since = int(body.get("since") or 0)
    changes = body.get("changes") or []
    settings = body.get("settings") or {}
    if not isinstance(changes, list) or not isinstance(settings, dict) or len(changes) > 5000:
        raise ValueError("bad body")
    with LOCK, conn() as c:
        now = tick()
        for ch in changes:
            if not isinstance(ch, dict):
                continue
            iid, cat, n, p, upd = ch.get("id"), ch.get("cat"), ch.get("n"), num(ch.get("p")), ch.get("upd")
            if not (isinstance(iid, str) and ID_RE.match(iid) and cat in CATS and isinstance(n, str)
                    and p is not None and isinstance(upd, (int, float))):
                continue
            row = c.execute("SELECT upd FROM items WHERE id=?", (iid,)).fetchone()
            if row is None or upd > row["upd"]:
                c.execute("INSERT OR REPLACE INTO items(id,cat,n,p,upd,del,srv) VALUES(?,?,?,?,?,?,?)",
                          (iid, cat, n[:200], p, int(upd), 1 if ch.get("del") else 0, now))
        for k, v in settings.items():
            if k not in SKEYS or not isinstance(v, dict):
                continue
            val, upd = num(v.get("v")), v.get("upd")
            if val is None or not isinstance(upd, (int, float)):
                continue
            row = c.execute("SELECT upd FROM settings WHERE k=?", (k,)).fetchone()
            if row is None or upd > row["upd"]:
                c.execute("INSERT OR REPLACE INTO settings(k,v,upd,srv) VALUES(?,?,?,?)", (k, val, int(upd), now))
        items = [dict(r) for r in c.execute(
            "SELECT id,cat,n,p,upd,del FROM items WHERE srv>? ORDER BY srv", (since,))]
        sets = {r["k"]: {"v": r["v"], "upd": r["upd"]} for r in c.execute(
            "SELECT k,v,upd FROM settings WHERE srv>?", (since,))}
    return {"now": now, "items": items, "settings": sets}


class H(BaseHTTPRequestHandler):
    server_version = "NanoCalc/1.0"

    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self._cors()
        self.end_headers()
        self.wfile.write(data)

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path.split("?")[0] in ("/api/ping", "/"):
            return self._send(200, {"ok": True, "app": "nano-calc"})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path.split("?")[0] != "/api/sync":
            return self._send(404, {"error": "not found"})
        if not KEY or not hmac.compare_digest(self.headers.get("X-Key", ""), KEY):
            return self._send(401, {"error": "bad key"})
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if size > 2_000_000:
                return self._send(413, {"error": "too large"})
            body = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
            return self._send(200, sync(body))
        except (ValueError, json.JSONDecodeError):
            return self._send(400, {"error": "bad request"})

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    if not KEY:
        raise SystemExit("NANO_KEY не задан")
    init()
    print(f"Nano-calc server on {HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), H).serve_forever()
