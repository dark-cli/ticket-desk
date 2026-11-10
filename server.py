#!/usr/bin/env python3
"""Ticket Desk: a virtual receipt printer. Standard library only, 127.0.0.1 only."""
import json
import math
import os
import queue
import sqlite3
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = int(os.environ.get("TICKET_DESK_PORT", "4747"))
DATA = Path(os.environ.get("TICKET_DESK_DATA", ROOT / "data"))
KINDS = {"URGENT", "ASK", "DONE", "FYI"}
STATES = {"tray", "desk", "trash"}
MAX_BODY = 1024 * 1024
LONG_POLL_MAX = 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  lines TEXT NOT NULL,
  sender TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'tray',
  x REAL,
  y REAL,
  z INTEGER NOT NULL DEFAULT 0,
  trashed_at TEXT
);
CREATE TABLE IF NOT EXISTS comments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
  author TEXT NOT NULL CHECK (author IN ('owner', 'agent')),
  text TEXT NOT NULL,
  created_at TEXT NOT NULL,
  handled INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS comments_ticket ON comments(ticket_id);
"""


class BadRequest(Exception):
    pass


class NotFound(Exception):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean_text(value, what):
    if not isinstance(value, str) or not value.strip():
        raise BadRequest(f"{what} must be non-empty text")
    return value.strip()


class Desk:
    """All the storage. One connection, one lock: this is one person's desk."""

    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()
        self.new_comment = threading.Condition(self.lock)

    def _comments(self, ticket_id):
        rows = self.db.execute(
            "SELECT * FROM comments WHERE ticket_id = ? ORDER BY id", (ticket_id,)
        )
        return [
            {
                "id": c["id"],
                "author": c["author"],
                "text": c["text"],
                "createdAt": c["created_at"],
                "handled": bool(c["handled"]),
            }
            for c in rows
        ]

    def _shape(self, row):
        return {
            "id": row["id"],
            "kind": row["kind"],
            "title": row["title"],
            "lines": json.loads(row["lines"]),
            "from": row["sender"],
            "createdAt": row["created_at"],
            "state": row["state"],
            "x": row["x"],
            "y": row["y"],
            "z": row["z"],
            "trashedAt": row["trashed_at"],
            "comments": self._comments(row["id"]),
        }

    def get(self, ticket_id):
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
            ).fetchone()
            if row is None:
                raise NotFound(f"no ticket #{ticket_id}")
            return self._shape(row)

    def all(self):
        with self.lock:
            rows = self.db.execute("SELECT * FROM tickets ORDER BY id").fetchall()
            return [self._shape(r) for r in rows]

    def create(self, body):
        kind = clean_text(body.get("kind"), "kind").upper()
        if kind not in KINDS:
            raise BadRequest("kind must be URGENT, ASK, DONE or FYI")
        title = clean_text(body.get("title"), "title")
        lines = body.get("lines", [])
        if not isinstance(lines, list) or not all(isinstance(l, str) for l in lines):
            raise BadRequest("lines must be a list of text")
        split = [part for line in lines for part in line.split("\n")]
        sender = body.get("from") or ""
        if not isinstance(sender, str):
            raise BadRequest("from must be text")
        with self.lock, self.db:
            cur = self.db.execute(
                "INSERT INTO tickets (kind, title, lines, sender, created_at) VALUES (?,?,?,?,?)",
                (kind, title, json.dumps(split, ensure_ascii=False), sender.strip(), now()),
            )
            return self.get(cur.lastrowid)

    def update(self, ticket_id, body):
        with self.lock, self.db:
            ticket = self.get(ticket_id)
            state = body.get("state", ticket["state"])
            if state not in STATES:
                raise BadRequest("state must be tray, desk or trash")
            x, y = ticket["x"], ticket["y"]
            for name in ("x", "y"):
                if name in body:
                    value = body[name]
                    valid = isinstance(value, (int, float)) and not isinstance(value, bool)
                    if not valid or not math.isfinite(value):
                        raise BadRequest(f"{name} must be a number")
            x, y = body.get("x", x), body.get("y", y)
            if state == "desk" and (x is None or y is None):
                raise BadRequest("a ticket on the desk needs x and y")
            z = ticket["z"]
            if body.get("front"):
                z = self.db.execute("SELECT COALESCE(MAX(z), 0) + 1 FROM tickets").fetchone()[0]
            trashed = ticket["trashedAt"]
            if state == "trash" and ticket["state"] != "trash":
                trashed = now()
            elif state != "trash":
                trashed = None
            self.db.execute(
                "UPDATE tickets SET state=?, x=?, y=?, z=?, trashed_at=? WHERE id=?",
                (state, x, y, z, trashed, ticket_id),
            )
            return self.get(ticket_id)

    def delete(self, ticket_id):
        with self.lock, self.db:
            self.get(ticket_id)
            self.db.execute("DELETE FROM tickets WHERE id = ?", (ticket_id,))

    def comment(self, ticket_id, text):
        text = clean_text(text, "comment")
        with self.lock, self.db:
            self.get(ticket_id)
            self.db.execute(
                "INSERT INTO comments (ticket_id, author, text, created_at) VALUES (?,'owner',?,?)",
                (ticket_id, text, now()),
            )
            self.new_comment.notify_all()
            return self.get(ticket_id)

    def mark_handled(self, ticket_id):
        with self.lock, self.db:
            self.get(ticket_id)
            self.db.execute(
                "UPDATE comments SET handled = 1 WHERE ticket_id = ? AND author = 'owner' AND handled = 0",
                (ticket_id,),
            )
            return self.get(ticket_id)

    def reply(self, ticket_id, text):
        text = clean_text(text, "reply")
        with self.lock, self.db:
            self.mark_handled(ticket_id)
            self.db.execute(
                "INSERT INTO comments (ticket_id, author, text, created_at, handled) VALUES (?,'agent',?,?,1)",
                (ticket_id, text, now()),
            )
            return self.get(ticket_id)

    def inbox(self, sender=None):
        query = """SELECT * FROM tickets t WHERE EXISTS (
                     SELECT 1 FROM comments c
                     WHERE c.ticket_id = t.id AND c.author = 'owner' AND c.handled = 0)"""
        args = ()
        if sender:
            query += " AND t.sender = ?"
            args = (sender,)
        with self.lock:
            rows = self.db.execute(query + " ORDER BY t.id", args).fetchall()
            return [self._shape(r) for r in rows]

    def wait_inbox(self, sender, seconds):
        with self.new_comment:
            self.new_comment.wait_for(lambda: self.inbox(sender), timeout=seconds)
            return self.inbox(sender)


class Bus:
    """Live updates: one queue per open page."""

    def __init__(self):
        self.lock = threading.Lock()
        self.subscribers = set()

    def subscribe(self):
        q = queue.Queue(maxsize=1000)
        with self.lock:
            self.subscribers.add(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.subscribers.discard(q)

    def publish(self, message):
        with self.lock:
            for q in list(self.subscribers):
                try:
                    q.put_nowait(message)
                except queue.Full:
                    self.subscribers.discard(q)


desk = None
page = b""  # read once at startup: a page being edited on disk never reaches an open browser
bus = Bus()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "TicketDesk"

    def log_message(self, *args):
        pass

    # ── Local-only guards ─────────────────────────────────────────────
    # 127.0.0.1 alone doesn't stop a web page in the owner's browser from
    # calling us, and comment text is read by agents as the owner's words.

    def allowed_hosts(self):
        return {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}

    def host_ok(self):
        return self.headers.get("Host", "") in self.allowed_hosts()

    def write_ok(self):
        origin = self.headers.get("Origin")
        if origin is not None:
            parts = urlsplit(origin)
            if parts.scheme != "http" or parts.netloc not in self.allowed_hosts():
                return False
        content_type = self.headers.get("Content-Type", "").split(";")[0].strip()
        return content_type == "application/json"

    # ── Responses ─────────────────────────────────────────────────────

    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_page(self):
        body = page
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise BadRequest("bad Content-Length")
        if length > MAX_BODY:
            self.close_connection = True
            raise BadRequest("too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            raise BadRequest("body must be JSON")
        if not isinstance(body, dict):
            raise BadRequest("body must be a JSON object")
        return body

    def stream_events(self):
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        q = bus.subscribe()
        try:
            self.wfile.write(b"retry: 2000\n\n")
            self.wfile.flush()
            while True:
                try:
                    message = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                data = json.dumps(message, ensure_ascii=False)
                self.wfile.write(f"data: {data}\n\n".encode())
                self.wfile.flush()
        except OSError:
            pass
        finally:
            bus.unsubscribe(q)

    # ── Routes ────────────────────────────────────────────────────────

    def handle_errors(self, action):
        try:
            if not self.host_ok():
                self.close_connection = True
                self.send_json(403, {"error": "wrong host"})
                return
            action()
        except BadRequest as e:
            self.send_json(400, {"error": str(e)})
        except NotFound as e:
            self.send_json(404, {"error": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def do_GET(self):
        self.handle_errors(self.route_get)

    def do_POST(self):
        self.handle_errors(self.route_write)

    def do_PATCH(self):
        self.handle_errors(self.route_write)

    def do_DELETE(self):
        self.handle_errors(self.route_write)

    def route_get(self):
        url = urlsplit(self.path)
        if url.path == "/":
            self.send_page()
        elif url.path == "/events":
            self.stream_events()
        elif url.path == "/api/tickets":
            self.send_json(200, desk.all())
        elif url.path == "/api/inbox":
            query = parse_qs(url.query)
            sender = query.get("from", [None])[0]
            try:
                wait = min(float(query.get("wait", ["0"])[0]), LONG_POLL_MAX)
            except ValueError:
                raise BadRequest("wait must be a number of seconds")
            found = desk.wait_inbox(sender, wait) if wait > 0 else desk.inbox(sender)
            self.send_json(200, found)
        else:
            self.send_json(404, {"error": "not found"})

    def route_write(self):
        if not self.write_ok():
            self.close_connection = True
            self.send_json(403, {"error": "this request can only come from the desk or the ticket command"})
            return
        body = self.read_json()
        parts = urlsplit(self.path).path.strip("/").split("/")
        method = self.command
        if parts == ["api", "tickets"] and method == "POST":
            ticket = desk.create(body)
            bus.publish({"type": "new", "ticket": ticket})
            self.send_json(201, ticket)
            return
        if len(parts) < 3 or parts[:2] != ["api", "tickets"] or not parts[2].isdecimal():
            self.send_json(404, {"error": "not found"})
            return
        ticket_id = int(parts[2])
        action = parts[3] if len(parts) == 4 else None
        if len(parts) == 3 and method == "PATCH":
            ticket = desk.update(ticket_id, body)
        elif len(parts) == 3 and method == "DELETE":
            desk.delete(ticket_id)
            bus.publish({"type": "delete", "id": ticket_id})
            self.send_json(200, {"deleted": ticket_id})
            return
        elif action == "comments" and method == "POST":
            ticket = desk.comment(ticket_id, body.get("text"))
        elif action == "reply" and method == "POST":
            ticket = desk.reply(ticket_id, body.get("text"))
        elif action == "ack" and method == "POST":
            ticket = desk.mark_handled(ticket_id)
        else:
            self.send_json(404, {"error": "not found"})
            return
        bus.publish({"type": "update", "ticket": ticket})
        self.send_json(200, ticket)


def main():
    global desk, page
    page = (ROOT / "index.html").read_bytes()
    desk = Desk(DATA / "desk.sqlite3")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Ticket Desk on http://{HOST}:{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
