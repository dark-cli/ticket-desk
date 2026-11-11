#!/usr/bin/env python3
"""Ticket Desk: a virtual receipt printer. aiohttp (HTTP and WebSocket on one port), 127.0.0.1 only."""
import asyncio
import base64
import hashlib
import json
import logging
import math
import os
import sqlite3
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import jwt
from aiohttp import WSMsgType, web

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = int(os.environ.get("TICKET_DESK_PORT", "4747"))
DATA = Path(os.environ.get("TICKET_DESK_DATA", ROOT / "data"))
KINDS = {"URGENT", "ASK", "DONE", "FYI"}
STATES = {"tray", "desk", "trash"}
MAX_BODY = 1024 * 1024
LONG_POLL_MAX = 60
HEARTBEAT_SECONDS = 20  # protocol pings: a peer that stops answering is closed
APP_PING_SECONDS = 10   # a message the page can see, so the page can tell a dead socket too

log = logging.getLogger("ticket-desk")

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
    """All the storage. Called only from the event loop, so one connection is enough."""

    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        # Who wrote it (a people.json id): added later, so older rows have none (they were all the owner's)
        for table, column in (("comments", "person"), ("tickets", "opened_by")):
            names = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if column not in names:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
        self.db.commit()

    @staticmethod
    def _who(person_id):
        """A writer as the CLI and page show them: id, name, whether it is the owner (no id: the owner, from before)."""
        person = people.get(person_id) if person_id else people.owner()
        if person is None:
            return {"person": person_id, "name": None, "byOwner": not person_id}
        return {"person": person["id"], "name": person["name"], "byOwner": bool(person.get("owner"))}

    def _comments(self, ticket_id):
        rows = self.db.execute("SELECT * FROM comments WHERE ticket_id = ? ORDER BY id", (ticket_id,))
        return [
            {"id": c["id"], "author": c["author"], "text": c["text"], "createdAt": c["created_at"], "handled": bool(c["handled"]),
             **(self._who(c["person"]) if c["author"] == "owner" else {})}
            for c in rows
        ]

    def _shape(self, row):
        return {
            "id": row["id"], "kind": row["kind"], "title": row["title"], "lines": json.loads(row["lines"]),
            "from": row["sender"], "createdAt": row["created_at"], "state": row["state"],
            "x": row["x"], "y": row["y"], "z": row["z"], "trashedAt": row["trashed_at"],
            "comments": self._comments(row["id"]),
            **({"openedBy": self._who(row["opened_by"])} if row["kind"] == "OWNER" else {}),
        }

    def get(self, ticket_id):
        row = self.db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if row is None:
            raise NotFound(f"no ticket #{ticket_id}")
        return self._shape(row)

    def all(self):
        return [self._shape(r) for r in self.db.execute("SELECT * FROM tickets ORDER BY id").fetchall()]

    def create(self, body):
        kind = clean_text(body.get("kind"), "kind").upper()
        if kind not in KINDS:
            raise BadRequest("kind must be URGENT, ASK, DONE or FYI")
        title = clean_text(body.get("title"), "title")
        lines = body.get("lines", [])
        if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
            raise BadRequest("lines must be a list of text")
        split = [part for line in lines for part in line.split("\n")]
        sender = body.get("from") or ""
        if not isinstance(sender, str):
            raise BadRequest("from must be text")
        with self.db:
            cur = self.db.execute(
                "INSERT INTO tickets (kind, title, lines, sender, created_at) VALUES (?,?,?,?,?)",
                (kind, title, json.dumps(split, ensure_ascii=False), sender.strip(), now()),
            )
        return self.get(cur.lastrowid)

    def open(self, body, person=None):
        """A ticket the owner opens for an agent: on his desk at once, his message its first comment."""
        to = clean_text(body.get("to"), "to")
        title = clean_text(body.get("title"), "title")
        text = clean_text(body.get("text"), "message")
        x, y = body.get("x"), body.get("y")
        for value in (x, y):
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
                raise BadRequest("x and y must be numbers")
        with self.db:
            z = self.db.execute("SELECT COALESCE(MAX(z), 0) + 1 FROM tickets").fetchone()[0]
            cur = self.db.execute(
                "INSERT INTO tickets (kind, title, lines, sender, created_at, state, x, y, z, opened_by)"
                " VALUES ('OWNER',?,'[]',?,?,'desk',?,?,?,?)",
                (title, to, now(), x, y, z, person),
            )
            self.db.execute(
                "INSERT INTO comments (ticket_id, author, text, created_at, person) VALUES (?,'owner',?,?,?)",
                (cur.lastrowid, text, now(), person),
            )
        return self.get(cur.lastrowid)

    def senders(self):
        rows = self.db.execute(
            "SELECT sender FROM tickets WHERE sender != '' GROUP BY sender ORDER BY MAX(id) DESC"
        ).fetchall()
        return [r[0] for r in rows]

    def update(self, ticket_id, body):
        ticket = self.get(ticket_id)
        state = body.get("state", ticket["state"])
        if state not in STATES:
            raise BadRequest("state must be tray, desk or trash")
        for name in ("x", "y"):
            if name in body:
                value = body[name]
                valid = isinstance(value, (int, float)) and not isinstance(value, bool)
                if not valid or not math.isfinite(value):
                    raise BadRequest(f"{name} must be a number")
        x, y = body.get("x", ticket["x"]), body.get("y", ticket["y"])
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
        with self.db:
            self.db.execute(
                "UPDATE tickets SET state=?, x=?, y=?, z=?, trashed_at=? WHERE id=?",
                (state, x, y, z, trashed, ticket_id),
            )
        return self.get(ticket_id)

    def delete(self, ticket_id):
        self.get(ticket_id)
        with self.db:
            self.db.execute("DELETE FROM tickets WHERE id = ?", (ticket_id,))

    def comment(self, ticket_id, text, person=None):
        text = clean_text(text, "comment")
        self.get(ticket_id)
        with self.db:
            self.db.execute(
                "INSERT INTO comments (ticket_id, author, text, created_at, person) VALUES (?,'owner',?,?,?)",
                (ticket_id, text, now(), person),
            )
        return self.get(ticket_id)

    def mark_handled(self, ticket_id):
        self.get(ticket_id)
        with self.db:
            self.db.execute(
                "UPDATE comments SET handled = 1 WHERE ticket_id = ? AND author = 'owner' AND handled = 0",
                (ticket_id,),
            )
        return self.get(ticket_id)

    def reply(self, ticket_id, text):
        text = clean_text(text, "reply")
        self.mark_handled(ticket_id)
        with self.db:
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
        return [self._shape(r) for r in self.db.execute(query + " ORDER BY t.id", args).fetchall()]


class Hub:
    """The open pages' sockets, and a signal for agents waiting on comments."""

    def __init__(self):
        self.sockets = set()
        self.comment_signal = asyncio.Event()

    async def publish(self, message):
        data = json.dumps(message, ensure_ascii=False)
        sockets = list(self.sockets)
        results = await asyncio.gather(
            *(asyncio.wait_for(ws.send_str(data), 5) for ws in sockets), return_exceptions=True
        )
        failed = [ws for ws, result in zip(sockets, results) if isinstance(result, BaseException)]
        for ws in failed:
            self.sockets.discard(ws)
            await ws.close()
        what = message.get("id") or message.get("ticket", {}).get("id")
        log.info("pushed %s #%s to %d of %d sockets", message["type"], what, len(sockets) - len(failed), len(sockets))

    def comment_arrived(self):
        self.comment_signal.set()
        self.comment_signal = asyncio.Event()


desk = None
hub = None
page = b""  # read once at startup: a page being edited on disk never reaches an open browser
version = ""  # the page's hash: an open page with another one reloads itself (index.html, PAGE_VERSION)


LOCAL_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
LOOPBACK = {"127.0.0.1", "::1"}
# Cloudflare adds these to everything it forwards; a request with any of them came through the tunnel.
TUNNEL_HEADERS = ("Cf-Access-Jwt-Assertion", "Cf-Ray", "Cf-Connecting-Ip")
ACCESS_FILE = DATA / "access.json"
DEFAULT_HOSTNAME = "desk.kaleem.dev"


class Access:
    """Cloudflare Access settings, from data/access.json (git-ignored), reread when the file changes.

    {"team": "...", "aud": "...", "emails": ["..."], "hostname": "desk.kaleem.dev"}
    team: the Zero Trust team name (https://<team>.cloudflareaccess.com).
    aud: the Access application's Audience (AUD) tag.
    emails: who may sign in. hostname: the public name the tunnel serves.
    certs_url: optional, only for tests; defaults to the team's certs.
    """

    def __init__(self, path):
        self.path = path
        self.stamp = None
        self.settings = None
        self.keys = None

    def load(self):
        try:
            stamp = self.path.stat().st_mtime_ns
        except FileNotFoundError:
            self.stamp, self.settings, self.keys = None, None, None
            return None
        if stamp != self.stamp:
            self.stamp = stamp
            self.settings, self.keys = None, None
            try:
                raw = json.loads(self.path.read_text())
                team, aud, emails = raw.get("team"), raw.get("aud"), raw.get("emails")
                if isinstance(team, str) and team.strip() and isinstance(aud, str) and aud.strip() \
                        and isinstance(emails, list) and emails and all(isinstance(e, str) and "@" in e for e in emails):
                    team = team.strip()
                    self.settings = {
                        "team": team, "aud": aud.strip(), "emails": {e.strip().lower() for e in emails},
                        "hostname": str(raw.get("hostname") or DEFAULT_HOSTNAME).strip().lower(),
                        "issuer": f"https://{team}.cloudflareaccess.com",
                        "certs": raw.get("certs_url") or f"https://{team}.cloudflareaccess.com/cdn-cgi/access/certs",
                    }
                    # Cached signing keys; an unknown key id makes it fetch the certs again, at most
                    # every 30 s (the library's cooldown), so forged key ids can't flood Cloudflare.
                    self.keys = jwt.PyJWKClient(self.settings["certs"], cache_jwk_set=True, lifespan=3600, timeout=10)
                else:
                    log.warning("access.json is incomplete: tunnel requests stay refused")
            except (ValueError, OSError) as e:
                log.warning("access.json can't be read (%s): tunnel requests stay refused", type(e).__name__)
        return self.settings

    def check(self, token):
        """Returns the signed-in email, or raises with the reason. Runs in a thread: it may fetch certs."""
        settings = self.settings
        signing = self.keys.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token, signing.key, algorithms=["RS256"], audience=settings["aud"], issuer=settings["issuer"],
            options={"require": ["exp", "aud", "iss"]},
        )
        email = claims.get("email")
        if not isinstance(email, str) or email.strip().lower() not in settings["emails"] | people.emails():
            # Partly hidden in the log, enough to see a mismatch: "al…@gmail.com", or what the token held instead
            shown = f"{email[:2]}…@{email.partition('@')[2]}" if isinstance(email, str) and "@" in email \
                else f"no email (claims: {', '.join(sorted(claims))})"
            log.warning("signed in as %s, not an allowed email", shown)
            raise PermissionError("email not allowed")
        return email


access = Access(ACCESS_FILE)


class People:
    """Who uses the desk, from data/people.json (git-ignored), reread when it changes:
    {"people": [{"id", "name", "owner": bool, "emails": [...], "github": "login" | "initials": "ZL"}]}.
    Their emails may sign in through the tunnel (with access.json's); from this PC it is the owner.
    A GitHub avatar is fetched once and kept in data/avatars/, then served inline (the page loads nothing else)."""

    def __init__(self, path):
        self.path = path
        self.stamp = None
        self.list = []

    def load(self):
        try:
            stamp = self.path.stat().st_mtime_ns
        except FileNotFoundError:
            self.stamp, self.list = None, []
            return self.list
        if stamp != self.stamp:
            self.stamp = stamp
            try:
                raw = json.loads(self.path.read_text()).get("people", [])
                self.list = [p for p in raw if isinstance(p, dict) and isinstance(p.get("id"), str) and isinstance(p.get("name"), str)]
            except (ValueError, OSError) as e:
                log.warning("people.json can't be read (%s)", type(e).__name__)
                self.list = []
        return self.list

    def by_email(self, email):
        email = email.strip().lower()
        return next((p for p in self.load() if email in {e.strip().lower() for e in p.get("emails", [])}), None)

    def owner(self):
        return next((p for p in self.load() if p.get("owner")), None)

    def get(self, person_id):
        return next((p for p in self.load() if p["id"] == person_id), None)

    def emails(self):
        return {e.strip().lower() for p in self.load() for e in p.get("emails", []) if isinstance(e, str) and "@" in e}

    def avatar(self, person):
        login = person.get("github")
        if not isinstance(login, str) or not login.replace("-", "").isalnum():
            return None
        cached = DATA / "avatars" / f"{login}.png"
        if not cached.exists():
            try:
                with urllib.request.urlopen(f"https://github.com/{login}.png?size=96", timeout=10) as r:
                    data = r.read(512 * 1024)
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_bytes(data)
            except (OSError, ValueError) as e:
                log.warning("avatar for %s not fetched (%s)", login, type(e).__name__)
                return None
        return "data:image/png;base64," + base64.b64encode(cached.read_bytes()).decode()

    def public(self):
        """What the page shows: never the emails."""
        return [{"id": p["id"], "name": p["name"], "owner": bool(p.get("owner")),
                 "initials": p.get("initials") or "".join(w[0] for w in p["name"].split()[:2]).upper(),
                 "avatar": self.avatar(p)} for p in self.load()]


people = People(DATA / "people.json")


def public_hostname():
    settings = access.load()
    return settings["hostname"] if settings else DEFAULT_HOSTNAME


def allowed_hosts():
    return LOCAL_HOSTS | {public_hostname()}


def allowed_origins():
    return {"http://" + host for host in LOCAL_HOSTS} | {"https://" + public_hostname()}


def json_response(payload, status=200):
    return web.json_response(payload, status=status, dumps=lambda v: json.dumps(v, ensure_ascii=False),
                             headers={"Cache-Control": "no-store"})


# ── Local-only guards ─────────────────────────────────────────────────
# 127.0.0.1 alone doesn't stop a web page in the owner's browser from
# calling us, and comment text is read by agents as the owner's words.

def through_tunnel(request):
    return request.host not in LOCAL_HOSTS or any(name in request.headers for name in TUNNEL_HEADERS)


async def authorised(request):
    """The one login check. Every request passes here first: the page, the API, the socket, the CLI.
    From this PC (loopback, a local Host, no Cloudflare headers) nothing more is asked.
    Through the tunnel, a valid Cloudflare Access token for an allowed email is required."""
    if request.remote not in LOOPBACK:
        return False, "not from this machine"
    if not through_tunnel(request):
        owner = people.owner()
        request["person"] = owner["id"] if owner else None  # this PC is the owner's
        return True, None
    settings = access.load()
    if not settings:
        return False, "remote access is not configured"
    if request.host != settings["hostname"] and request.host not in LOCAL_HOSTS:
        return False, "unknown host"
    token = request.headers.get("Cf-Access-Jwt-Assertion") or request.cookies.get("CF_Authorization")
    if not token:
        return False, "no Access token"
    try:
        email = await asyncio.to_thread(access.check, token)
    except (jwt.PyJWTError, PermissionError) as e:
        return False, type(e).__name__
    person = people.by_email(email) or people.owner()  # an access.json email with no profile is the owner's
    request["person"] = person["id"] if person else None
    return True, None


@web.middleware
async def guard(request, handler):
    allowed, why = await authorised(request)
    if not allowed:
        log.warning("refused %s %s through the tunnel: %s", request.method, request.path, why)
        return json_response({"error": "not signed in"}, 403)
    if request.host not in allowed_hosts():
        return json_response({"error": "wrong host"}, 403)
    origin = request.headers.get("Origin")
    if origin is not None and origin not in allowed_origins() and (request.method != "GET" or request.path == "/ws"):
        log.warning("refused %s %s from origin %s", request.method, request.path, origin)
        return json_response({"error": "this request can only come from the desk or the ticket command"}, 403)
    if request.method in ("POST", "PATCH", "DELETE") and request.content_type != "application/json":
        return json_response({"error": "this request can only come from the desk or the ticket command"}, 403)
    try:
        return await handler(request)
    except BadRequest as e:
        return json_response({"error": str(e)}, 400)
    except NotFound as e:
        return json_response({"error": str(e)}, 404)


async def read_json(request):
    raw = await request.read()
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        raise BadRequest("body must be JSON")
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    return body


def ticket_id(request):
    return int(request.match_info["id"])


# ── Routes ────────────────────────────────────────────────────────────

async def index(request):
    return web.Response(body=page, content_type="text/html", charset="utf-8", headers={
        "Cache-Control": "no-cache",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    })


async def socket(request):
    ws = web.WebSocketResponse(heartbeat=HEARTBEAT_SECONDS)
    await ws.prepare(request)
    hub.sockets.add(ws)
    log.info("socket open via %s (%d live)", request.host, len(hub.sockets))

    async def app_ping():
        while not ws.closed:
            await asyncio.sleep(APP_PING_SECONDS)
            try:
                await ws.send_str('{"type":"ping"}')
            except (ConnectionError, RuntimeError):
                return

    pinger = asyncio.create_task(app_ping())
    try:
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(message.data)
            except ValueError:
                continue
            if not isinstance(data, dict) or data.get("type") != "hello":
                continue
            last = data.get("lastSeen")
            if not (last is None or (isinstance(last, int) and not isinstance(last, bool))):
                last = None
            tickets = desk.all()
            # What this page missed: newer than the last ticket it saw, still waiting in the tray.
            missed = [t["id"] for t in tickets if last is not None and t["id"] > last and t["state"] == "tray"]
            await ws.send_str(json.dumps({"type": "sync", "tickets": tickets, "missed": missed, "version": version}, ensure_ascii=False))
            log.info("socket hello, last seen #%s, %d missed", last, len(missed))
    finally:
        pinger.cancel()
        hub.sockets.discard(ws)
        log.info("socket closed (%d live)", len(hub.sockets))
    return ws


async def status(request):
    return json_response({"sockets": len(hub.sockets)})


async def list_tickets(request):
    return json_response(desk.all())


async def inbox(request):
    sender = request.query.get("from") or None
    try:
        wait = min(float(request.query.get("wait", "0")), LONG_POLL_MAX)
    except ValueError:
        raise BadRequest("wait must be a number of seconds")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(wait, 0)
    found = desk.inbox(sender)
    while not found and loop.time() < deadline:
        signal = hub.comment_signal
        try:
            await asyncio.wait_for(signal.wait(), deadline - loop.time())
        except TimeoutError:
            break
        found = desk.inbox(sender)
    return json_response(found)


async def create(request):
    ticket = desk.create(await read_json(request))
    log.info("printed #%d", ticket["id"])
    await hub.publish({"type": "new", "ticket": ticket})
    return json_response(ticket, 201)


async def open_ticket(request):
    ticket = desk.open(await read_json(request), request.get("person"))
    log.info("owner opened #%d", ticket["id"])
    hub.comment_arrived()
    await hub.publish({"type": "new", "ticket": ticket})
    return json_response(ticket, 201)


async def senders(request):
    return json_response(desk.senders())


async def people_list(request):
    """Names, avatars and who is looking: the page draws writers with them. Never the emails."""
    return json_response({"people": await asyncio.to_thread(people.public), "me": request.get("person")})


async def change(request):
    ticket = desk.update(ticket_id(request), await read_json(request))
    await hub.publish({"type": "update", "ticket": ticket})
    return json_response(ticket)


async def remove(request):
    number = ticket_id(request)
    desk.delete(number)
    await hub.publish({"type": "delete", "id": number})
    return json_response({"deleted": number})


async def comment(request):
    ticket = desk.comment(ticket_id(request), (await read_json(request)).get("text"), request.get("person"))
    hub.comment_arrived()
    await hub.publish({"type": "update", "ticket": ticket})
    return json_response(ticket)


async def reply(request):
    ticket = desk.reply(ticket_id(request), (await read_json(request)).get("text"))
    await hub.publish({"type": "update", "ticket": ticket})
    return json_response(ticket)


async def ack(request):
    ticket = desk.mark_handled(ticket_id(request))
    await hub.publish({"type": "update", "ticket": ticket})
    return json_response(ticket)


async def startup(app):
    global hub
    hub = Hub()


async def shutdown(app):
    for ws in list(hub.sockets):
        await ws.close(code=1001, message=b"server restarting")


def make_app():
    app = web.Application(middlewares=[guard], client_max_size=MAX_BODY)
    app.on_startup.append(startup)
    app.on_shutdown.append(shutdown)
    app.add_routes([
        web.get("/", index),
        web.get("/ws", socket),
        web.get("/api/status", status),
        web.get("/api/tickets", list_tickets),
        web.get("/api/inbox", inbox),
        web.post("/api/tickets", create),
        web.post("/api/tickets/open", open_ticket),
        web.get("/api/senders", senders),
        web.get("/api/people", people_list),
        web.patch(r"/api/tickets/{id:\d+}", change),
        web.delete(r"/api/tickets/{id:\d+}", remove),
        web.post(r"/api/tickets/{id:\d+}/comments", comment),
        web.post(r"/api/tickets/{id:\d+}/reply", reply),
        web.post(r"/api/tickets/{id:\d+}/ack", ack),
    ])
    return app


def main():
    global desk, page, version
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    page = (ROOT / "index.html").read_bytes()
    version = hashlib.sha256(page + b"".join((ROOT / "vendor" / n).read_bytes() for n in ("marked.min.js", "purify.min.js"))).hexdigest()[:12]
    page = page.replace(b"__PAGE_VERSION__", version.encode(), 1)
    # Markdown in tickets: marked and DOMPurify (pinned, in vendor/), inlined so the page needs no other source
    vendor = b"".join(b"<script>" + (ROOT / "vendor" / name).read_bytes().replace(b"</script", b"<\\/script") + b"</script>"
                      for name in ("marked.min.js", "purify.min.js"))
    page = page.replace(b"<!--VENDOR-->", vendor, 1)
    desk = Desk(DATA / "desk.sqlite3")
    log.info("Ticket Desk on http://%s:%d", HOST, PORT)
    web.run_app(make_app(), host=HOST, port=PORT, access_log=None, print=None, shutdown_timeout=1)


if __name__ == "__main__":
    main()
