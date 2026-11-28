#!/usr/bin/env python3
"""Ticket Desk: a virtual receipt printer. aiohttp (HTTP and WebSocket on one port), 127.0.0.1 only."""
import asyncio
import base64
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import sqlite3
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import jwt
from aiohttp import WSMsgType, web

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = int(os.environ.get("TICKET_DESK_PORT", "4747"))
DATA = Path(os.environ.get("TICKET_DESK_DATA", ROOT / "data"))
# A ticket's kind: what it is, set when printed, never where it stands (that is its state). Shown as:
# OWNER Request (a person to an agent) · ASK Question · URGENT Urgent · REPORT Report · TRACK Tracker · FYI Note
KINDS = {"URGENT", "ASK", "REPORT", "FYI", "TRACK"}
# Other words for them (DONE was the report's old name: "done" is a state, never a kind)
KIND_ALIASES = {"DONE": "REPORT", "QUESTION": "ASK", "NOTE": "FYI", "TRACKER": "TRACK", "REQUEST": "OWNER"}


def norm_kind(value, default=None, owner_ok=False):
    kind = str(value or default or "").strip().upper()
    kind = KIND_ALIASES.get(kind, kind)
    if kind not in KINDS | ({"OWNER"} if owner_ok else set()):
        raise BadRequest("kind must be " + ("REQUEST, " if owner_ok else "") + "QUESTION (ASK), URGENT, REPORT, TRACK or NOTE (FYI)")
    return kind
AGENT_STATES = {"working": "working", "needs-you": "needs", "done": "done"}  # ticket state ID ... -> stored value
STATES = {"tray", "desk", "trash"}
MAX_BODY = 1024 * 1024
MAX_FILE = 20 * 1024 * 1024    # each attachment
MAX_FILES = 10                 # per upload, and per comment
PENDING_HOURS = 24             # an upload no comment took is removed after this
# Shown in the page; anything else (svg and html too) is only ever served as a download
IMAGE_TYPES = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff", "image/gif": b"GIF8", "image/webp": None}
LONG_POLL_MAX = 60
HEARTBEAT_SECONDS = 20  # protocol pings: a peer that stops answering is closed
APP_PING_SECONDS = 10   # a message the page can see, so the page can tell a dead socket too
# Roles, weakest first; each holds the ones before it. The owner always has "all" and alone admits agents and sets roles.
ROLES = ("read", "reply", "create", "own", "all")
ROLE_NAMES = {"read": "Read only", "reply": "Read and reply", "create": "Create tickets",
              "own": "Manage own tickets", "all": "Manage all tickets"}
PEOPLE_DEFAULT_ROLE = "all"   # a teammate in people.json, until the owner sets another (what they had before roles)
AGENT_DEFAULT_ROLE = "own"
ONLINE_SECONDS = 180          # an agent heard from this recently is online (inbox --wait asks every 30 s)
SEEN_WRITE_SECONDS = 60       # how often an agent's "last heard from" is written to the database
JOIN_HOURS = 24               # an unanswered join request expires
MAX_PENDING_JOINS = 20
AGENT_PREFIX = "/api/agent/"  # the agents' API: token login, the one path Cloudflare Access lets through (Bypass)
# Other public names this desk is served under (a proxy elsewhere), comma separated, besides access.json's hostname
EXTRA_HOSTNAMES = {h.strip().lower() for h in os.environ.get("TICKET_DESK_HOSTNAMES", "").split(",") if h.strip()}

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
CREATE TABLE IF NOT EXISTS files (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id INTEGER REFERENCES tickets(id) ON DELETE CASCADE,
  comment_id INTEGER REFERENCES comments(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  type TEXT NOT NULL,
  size INTEGER NOT NULL,
  path TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS files_comment ON files(comment_id);
CREATE TABLE IF NOT EXISTS agents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,
  role TEXT NOT NULL,
  token_hash TEXT UNIQUE,          -- sha256 of the token; the token itself is shown once and never kept
  machine TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  last_seen TEXT,
  revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS joins (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  machine TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  secret_hash TEXT NOT NULL,       -- the asker polls with its secret; only then does an accepted request hand out the token
  created_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'accepted', 'refused', 'delivered')),
  role TEXT,
  agent_id INTEGER REFERENCES agents(id),
  decided_at TEXT
);
CREATE TABLE IF NOT EXISTS presence (
  agent TEXT NOT NULL,             -- the token agent's name, or "this PC"
  session TEXT NOT NULL,           -- its --from name
  last REAL NOT NULL,              -- when it was last heard from (unix seconds)
  working TEXT,                    -- {"ticket", "note", "since"} while it says it works on a ticket
  PRIMARY KEY (agent, session)
);
CREATE TABLE IF NOT EXISTS reads (    -- what each person has read: the same on every device they use
  person TEXT NOT NULL,
  ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
  seen INTEGER NOT NULL,           -- how many agent replies on it they have seen
  PRIMARY KEY (person, ticket_id)
);
CREATE TABLE IF NOT EXISTS reads_started (person TEXT PRIMARY KEY);  -- their first device set what counted as read
CREATE TABLE IF NOT EXISTS roles (
  member TEXT PRIMARY KEY,         -- person:<people.json id>
  role TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mentions (  -- an @ in a comment: the account or person it names gets it in their inbox
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
  comment_id INTEGER REFERENCES comments(id) ON DELETE CASCADE,
  member TEXT NOT NULL,            -- agent:<account name> or person:<people.json id>
  by TEXT NOT NULL DEFAULT '',     -- who wrote it: person:<id> or agent:<name>
  created_at TEXT NOT NULL,
  handled INTEGER NOT NULL DEFAULT 0   -- the mentioned agent replied or acked
);
CREATE INDEX IF NOT EXISTS mentions_ticket ON mentions(ticket_id);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);  -- one-time migrations done
CREATE TABLE IF NOT EXISTS labels (    -- the owner's names for a PC (host), a session or agent, or a person (#313, #314)
  kind TEXT NOT NULL CHECK (kind IN ('host', 'session', 'person')),
  key TEXT NOT NULL,               -- the PC's hostname, the session's --from name, the person's people.json id
  label TEXT NOT NULL,
  PRIMARY KEY (kind, key)
);
"""


class BadRequest(Exception):
    pass


class NotFound(Exception):
    pass


class Forbidden(Exception):
    pass


def rank(role):
    return ROLES.index(role) if role in ROLES else -1


def hash_secret(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


class Who:
    """Who is asking: a person (people.json, signed in or on this PC) or an agent (its token).
    `session` is an agent's --from name, for the online board."""

    def __init__(self, kind, id, name, role, owner=False, session=None, host=None, parent=None):
        self.kind, self.id, self.name, self.role, self.owner = kind, id, name, role, owner
        self.session = session or name
        self.host, self.parent = host, parent  # the PC it runs on and the session that runs it, when the client says

    @property
    def member(self):
        return f"{self.kind}:{self.id if self.kind == 'person' else self.name}"

    def need(self, role, what):
        if rank(self.role) < rank(role):
            raise Forbidden(f"your role ({ROLE_NAMES.get(self.role, self.role)}) can't {what}")

    def public(self):
        return {"kind": self.kind, "id": self.id, "name": self.name, "role": self.role, "owner": self.owner,
                "member": self.member}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean_text(value, what, empty_ok=False):
    if value is None and empty_ok:
        return ""
    if not isinstance(value, str) or not (value.strip() or empty_ok):
        raise BadRequest(f"{what} must be non-empty text")
    return value.strip()


def clean_group(value):
    """A ticket's group: a short name, or none (null or empty)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise BadRequest("group must be text")
    value = " ".join(value.split())[:40]
    return value or None


def file_ids(body):
    """The uploads a comment, reply or new ticket takes: a list of ids from POST /api/uploads."""
    ids = body.get("files") or []
    if not isinstance(ids, list) or len(ids) > MAX_FILES or \
            not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        raise BadRequest(f"files must be a list of at most {MAX_FILES} upload ids")
    return list(dict.fromkeys(ids))


def display_name(raw):
    """The name shown: the original's last part, without control characters, not too long."""
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C").strip()
    return name[:120] or "file"


def disk_name(name):
    """A name safe on any disk: letters, digits, dot, dash and underscore; never hidden, never a path."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", ascii_name).strip("._-") or "file"
    stem, dot, ext = safe.rpartition(".")
    if dot and stem:
        return f"{stem[:80]}.{ext[:10]}"
    return safe[:90]


def sniff_type(head):
    """An image type only when the bytes say so; anything else is a plain download."""
    for kind, magic in IMAGE_TYPES.items():
        if magic and head.startswith(magic):
            return kind
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


class Desk:
    """All the storage. Called only from the event loop, so one connection is enough."""

    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        # Columns added later, so older rows have none: who wrote it (a people.json id; none was the owner),
        # its group, the agent (token) that printed or replied, who it is assigned to and whether that agent has seen it
        for table, column, kind in (("comments", "person", "TEXT"), ("tickets", "opened_by", "TEXT"), ("tickets", "grp", "TEXT"),
                                    ("tickets", "agent_id", "INTEGER"), ("tickets", "assignee", "TEXT"),
                                    ("tickets", "assign_pending", "INTEGER NOT NULL DEFAULT 0"), ("comments", "agent_id", "INTEGER"),
                                    ("tickets", "pos", "REAL"), ("tickets", "rewrite_for", "TEXT"),
                                    ("tickets", "original", "TEXT"), ("tickets", "agent_state", "TEXT"),
                                    ("tickets", "agent_state_by", "TEXT"), ("tickets", "agent_state_at", "TEXT"),
                                    # A question form (#155): an agent's comment of kind 'ask' holds its questions in
                                    # data; the owner's 'answer' holds the answers and points at its ask (ask_id)
                                    ("comments", "kind", "TEXT"), ("comments", "data", "TEXT"), ("comments", "ask_id", "INTEGER"),
                                    # Accounts: a machine (ticket join) or a Claude Code session (ticket join-session)
                                    ("agents", "kind", "TEXT NOT NULL DEFAULT 'machine'"),
                                    ("joins", "kind", "TEXT NOT NULL DEFAULT 'machine'"),
                                    # Notifications (#273): when the mentioned person read it in their bell's list
                                    ("mentions", "read_at", "TEXT"),
                                    # Which PC (#313): the hostname a client sends (X-Desk-Host), per session and
                                    # per account; the session that runs an agent (X-Ticket-Session)
                                    ("presence", "host", "TEXT"), ("presence", "parent", "TEXT"),
                                    ("agents", "host", "TEXT")):
            names = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if column not in names:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
                if (table, column) == ("mentions", "read_at"):  # the bell starts clean: what came before counts as read
                    self.db.execute("UPDATE mentions SET read_at = ?", (now(),))
        self.db.execute("UPDATE tickets SET kind = 'REPORT' WHERE kind = 'DONE'")  # the report's old name
        # One answer per ask, even if two pages submit at once
        self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS comments_one_answer ON comments(ask_id) WHERE ask_id IS NOT NULL")
        self.db.commit()
        self._migrate_accounts(path)
        self._migrate_text_mentions()

    def _migrate_text_mentions(self):
        """Once: an @ of a person written in a comment's text before the desk read them there (agents wrote "@zuher"
        without --mention) becomes their notification, read, at the comment's time."""
        if self.db.execute("SELECT 1 FROM meta WHERE key = 'text-mentions-v1'").fetchone():
            return
        with self.db:
            for c in self.db.execute("SELECT id, ticket_id, author, text, created_at, person, agent_id FROM comments"
                                     " WHERE text LIKE '%@%'").fetchall():
                by = (f"person:{c['person'] or ''}" if c["author"] == "owner"
                      else f"agent:{self._agent_name(c['agent_id']) or ''}")
                have = {r[0] for r in self.db.execute("SELECT member FROM mentions WHERE comment_id = ?", (c["id"],))}
                for member in self.text_mentions(c["text"]):
                    if member not in have and member != by:
                        self.db.execute("INSERT INTO mentions (ticket_id, comment_id, member, by, created_at, read_at)"
                                        " VALUES (?,?,?,?,?,?)", (c["ticket_id"], c["id"], member, by, c["created_at"], now()))
            self.db.execute("INSERT INTO meta (key, value) VALUES ('text-mentions-v1', ?)", (now(),))

    def _migrate_accounts(self, path):
        """Once: every name agents used before accounts (--from senders, agent assignees, sessions on the board,
        who set a state or was asked to rewrite) becomes a session account, allowed, Manage all tickets (what
        "this PC" could do), so it keeps working. A backup is taken first (desk.sqlite3.bak-sessions)."""
        if self.db.execute("SELECT 1 FROM meta WHERE key = 'accounts-v1'").fetchone():
            return
        backup = path.with_name(path.name + ".bak-sessions")
        if not backup.exists():
            with sqlite3.connect(backup) as copy:
                self.db.backup(copy)
        names = set()
        for (n,) in self.db.execute(
                "SELECT sender FROM tickets WHERE sender != '' UNION SELECT substr(assignee, 7) FROM tickets"
                " WHERE assignee LIKE 'agent:%' UNION SELECT session FROM presence WHERE agent = 'this PC'"
                " UNION SELECT agent_state_by FROM tickets WHERE agent_state_by IS NOT NULL"
                " UNION SELECT rewrite_for FROM tickets WHERE rewrite_for IS NOT NULL"):
            try:
                names.add(self.clean_name(n))
            except BadRequest:
                pass
        names.discard("this PC")
        with self.db:
            for n in sorted(names):
                self.db.execute("INSERT OR IGNORE INTO agents (name, role, machine, created_at, kind) VALUES (?, 'all', 'this PC', ?, 'session')",
                                (n, now()))
            self.db.execute("INSERT INTO meta (key, value) VALUES ('accounts-v1', ?)", (now(),))
        log.info("accounts: %d names from before kept as session accounts", len(names))

    def rekey_presence(self):
        """A session on this PC that now has an account shows under it, not under "this PC" (idempotent)."""
        with self.db:
            for (n,) in self.db.execute("SELECT name FROM agents WHERE revoked = 0").fetchall():
                if self.db.execute("SELECT 1 FROM presence WHERE agent = ? AND session = ?", (n, n)).fetchone():
                    self.db.execute("DELETE FROM presence WHERE agent = 'this PC' AND session = ?", (n,))
                else:
                    self.db.execute("UPDATE presence SET agent = ? WHERE agent = 'this PC' AND session = ?", (n, n))

    @staticmethod
    def _who(person_id):
        """A writer as the CLI and page show them: id, name, whether it is the owner (no id: the owner, from before)."""
        person = people.get(person_id) if person_id else people.owner()
        if person is None:
            return {"person": person_id, "name": None, "byOwner": not person_id}
        return {"person": person["id"], "name": person["name"], "byOwner": bool(person.get("owner"))}

    @staticmethod
    def _answer_view(c, reveal):
        """An answer's text and data: a code masked (its text is kept masked), in clear only for the agent (reveal)."""
        data = json.loads(c["data"]) if c["data"] else None
        if c["kind"] != "answer" or not data or not any(a.get("code") for a in data.get("answers", [])):
            return c["text"], data
        if reveal:
            return answer_text(c["ask_id"], data["answers"]), data
        return c["text"], data | {"answers": mask_codes(data["answers"])}

    def _comments(self, ticket_id, mentions=None, reveal=False):
        rows = self.db.execute("SELECT * FROM comments WHERE ticket_id = ? ORDER BY id", (ticket_id,)).fetchall()
        files = {}
        for f in self.db.execute("SELECT * FROM files WHERE ticket_id = ? AND comment_id IS NOT NULL ORDER BY id", (ticket_id,)):
            files.setdefault(f["comment_id"], []).append(self._file(f))
        named = {}
        for m in mentions if mentions is not None else self._mentions(ticket_id):
            named.setdefault(m["commentId"], []).append(m)
        views = {c["id"]: self._answer_view(c, reveal) for c in rows}
        return [
            {"id": c["id"], "author": c["author"], "text": views[c["id"]][0], "createdAt": c["created_at"], "handled": bool(c["handled"]),
             "files": files.get(c["id"], []), "mentions": named.get(c["id"], []),
             **({"kind": c["kind"], "data": views[c["id"]][1], "askId": c["ask_id"]} if c["kind"] else {}),
             **(self._who(c["person"]) if c["author"] == "owner" else {"agentName": self._agent_name(c["agent_id"])})}
            for c in rows
        ]

    def _member(self, value):
        """agent:<name> or person:<id> as the page and CLI show it."""
        kind, _, key = value.partition(":")
        if kind == "person":
            person = people.get(key)
            return {"id": value, "kind": "person", "name": person["name"] if person else key}
        return {"id": value, "kind": "agent", "name": key}

    def _mentions(self, ticket_id):
        return [self._member(m["member"]) | {"commentId": m["comment_id"], "handled": bool(m["handled"]), "by": m["by"]}
                for m in self.db.execute("SELECT * FROM mentions WHERE ticket_id = ? ORDER BY id", (ticket_id,))]

    def clean_mentions(self, value):
        """A comment's mentions: agent:<name>, person:<id>, or a bare name (an account's, else a person's id or
        first name). Answers the members, each once."""
        if value is None or value == []:
            return []
        if not isinstance(value, list) or len(value) > 20 or not all(isinstance(v, str) for v in value):
            raise BadRequest("mentions must be a list of at most 20 names (agent:NAME or person:ID)")
        out = []
        for raw in value:
            raw = raw.strip().lstrip("@")
            kind, sep, key = raw.partition(":")
            if not sep:
                key = raw
                person = people.get(key) or next((p for p in people.load()
                                                  if p["name"].split()[0].lower() == key.lower()), None)
                kind = "person" if person and not self.account(key) else "agent"
                if kind == "person":
                    key = person["id"]
            if kind == "person":
                if not people.get(key):
                    raise BadRequest(f"no one called {key!r} is on the desk")
                member = f"person:{key}"
            elif kind == "agent":
                name = self.clean_name(key, "a mentioned agent's name")
                state, _ = self.account_state(name)
                if state in ("revoked", "denied"):
                    raise BadRequest(f"{name} is not allowed on the desk")
                member = f"agent:{name}"
            else:
                raise BadRequest("a mention must be agent:NAME or person:ID")
            if member not in out:
                out.append(member)
        return out

    MENTION_IN_TEXT = re.compile(r"(?<![\w@])@([A-Za-z][\w-]*)")

    @classmethod
    def text_mentions(cls, text):
        """The people an @ in the text names, by their id or first name (as the page's @ list writes them):
        person:<id>, each once. An agent's reply often says "@zuher" without listing the mention."""
        found = []
        for word in cls.MENTION_IN_TEXT.findall(str(text or "")):
            word = word.lower()
            person = people.get(word) or next((p for p in people.load() if p["name"].split()[0].lower() == word), None)
            if person and f"person:{person['id']}" not in found:
                found.append(f"person:{person['id']}")
        return found

    def _add_mentions(self, ticket_id, comment_id, members, by, text=None):
        """In the caller's transaction. The people @-named in the text count too; never the writer."""
        members = list(members) + [m for m in self.text_mentions(text) if m not in members]
        for m in members:
            if m == by:
                continue
            self.db.execute("INSERT INTO mentions (ticket_id, comment_id, member, by, created_at) VALUES (?,?,?,?,?)",
                            (ticket_id, comment_id, m, by, now()))

    # ── Accounts: who an agent name is ──
    def account(self, name):
        return self.db.execute("SELECT * FROM agents WHERE name = ?", (name,)).fetchone() if name else None

    def account_state(self, name):
        """allowed (an account), revoked, pending (asked to join, waiting for the owner), denied (the owner said no),
        or unknown (a name with no account: on this PC it still works, as before accounts)."""
        row = self.account(name)
        if row is not None:
            return ("revoked" if row["revoked"] else "allowed"), row
        ask = self.db.execute("SELECT status FROM joins WHERE name = ? ORDER BY id DESC LIMIT 1", (name,)).fetchone()
        if ask is not None and ask["status"] == "pending":
            return "pending", None
        if ask is not None and ask["status"] == "refused":
            return "denied", None
        return "unknown", None

    def _agent_name(self, agent_id):
        if not agent_id:
            return None
        row = self.db.execute("SELECT name FROM agents WHERE id = ?", (agent_id,)).fetchone()
        return row["name"] if row else None

    def _assignee(self, value):
        """A ticket's assignee as the page and CLI show it: person:<id> or agent:<name>."""
        if not value:
            return None
        kind, _, key = value.partition(":")
        if kind == "person":
            person = people.get(key)
            return {"id": value, "kind": "person", "name": person["name"] if person else key}
        return {"id": value, "kind": "agent", "name": key}

    def clean_assignee(self, value):
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise BadRequest("assignee must be text")
        kind, _, key = value.strip().partition(":")
        key = key.strip()
        if kind == "person" and people.get(key):
            return f"person:{key}"
        if kind == "agent" and key and len(key) <= 60 and not any(unicodedata.category(c)[0] == "C" for c in key):
            return f"agent:{key}"
        raise BadRequest("assignee must be person:<id> of someone on the desk, or agent:<name>")

    def owns(self, ticket, who):
        """A ticket is someone's own when they printed or opened it, or it is assigned to them."""
        if who.kind == "agent":
            return ticket["agentId"] == who.id or (ticket["assignee"] or {}).get("id") == who.member
        return (ticket.get("openedBy") or {}).get("person") == who.id \
            or (ticket["assignee"] or {}).get("id") == who.member

    def need_manage(self, ticket, who):
        if who.owner or rank(who.role) >= rank("all"):
            return
        if rank(who.role) >= rank("own") and self.owns(ticket, who):
            return
        raise Forbidden(f"your role ({ROLE_NAMES.get(who.role, who.role)}) can't change ticket #{ticket['id']}")

    @staticmethod
    def _file(f):
        # path: under the data folder, so the ticket command on this machine can open it in place
        return {"id": f["id"], "name": f["name"], "type": f["type"], "size": f["size"],
                "image": f["type"] in IMAGE_TYPES, "url": f"/api/files/{f['id']}", "path": f["path"]}

    # ── Attachments: uploaded first (POST /api/uploads), then taken by a comment ──
    def add_upload(self, name, kind, size, temp):
        """A finished upload, still pending in files/pending/<id>-<safe name> until a comment takes it."""
        with self.db:
            cur = self.db.execute(
                "INSERT INTO files (name, type, size, path, created_at) VALUES (?,?,?,'',?)", (name, kind, size, now()))
            rel = f"files/pending/{cur.lastrowid}-{disk_name(name)}"
            os.replace(temp, DATA / rel)
            self.db.execute("UPDATE files SET path = ? WHERE id = ?", (rel, cur.lastrowid))
        return self._file(self.db.execute("SELECT * FROM files WHERE id = ?", (cur.lastrowid,)).fetchone())

    def _check_uploads(self, ids):
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        found = self.db.execute(f"SELECT * FROM files WHERE id IN ({marks}) AND comment_id IS NULL", ids).fetchall()
        if len(found) != len(ids):
            raise BadRequest("an attachment is unknown or already sent: add it again")
        return found

    def _attach(self, rows, ticket_id, comment_id):
        """Moves pending uploads into files/<ticket>/ and links them to the comment (in the caller's transaction)."""
        for f in rows:
            rel = f"files/{ticket_id}/{Path(f['path']).name}"
            (DATA / rel).parent.mkdir(parents=True, exist_ok=True)
            os.replace(DATA / f["path"], DATA / rel)
            self.db.execute("UPDATE files SET ticket_id = ?, comment_id = ?, path = ? WHERE id = ?",
                            (ticket_id, comment_id, rel, f["id"]))

    def file(self, file_id):
        row = self.db.execute("SELECT * FROM files WHERE id = ? AND comment_id IS NOT NULL", (file_id,)).fetchone()
        if row is None or not (DATA / row["path"]).is_file():
            raise NotFound(f"no file {file_id}")
        return row

    def sweep_pending(self):
        """Uploads nobody sent within a day: their rows and files go."""
        cutoff = datetime.now(timezone.utc).timestamp() - PENDING_HOURS * 3600
        for f in self.db.execute("SELECT * FROM files WHERE comment_id IS NULL").fetchall():
            if datetime.fromisoformat(f["created_at"]).timestamp() < cutoff:
                if f["path"]:
                    (DATA / f["path"]).unlink(missing_ok=True)
                with self.db:
                    self.db.execute("DELETE FROM files WHERE id = ?", (f["id"],))
        for stray in (DATA / "files" / "pending").glob(".upload-*"):
            stray.unlink(missing_ok=True)

    def _shape(self, row, reveal=False):
        mentions = self._mentions(row["id"])
        return {
            "id": row["id"], "kind": row["kind"], "title": row["title"], "lines": json.loads(row["lines"]),
            "from": row["sender"], "createdAt": row["created_at"], "state": row["state"],
            "x": row["x"], "y": row["y"], "z": row["z"], "trashedAt": row["trashed_at"],
            "group": row["grp"] or "",
            "pos": row["pos"],
            "assignee": self._assignee(row["assignee"]), "assignPending": bool(row["assign_pending"]),
            "agentId": row["agent_id"], "agentName": self._agent_name(row["agent_id"]),
            "comments": self._comments(row["id"], mentions, reveal),
            "mentions": mentions,
            **({"openedBy": self._who(row["opened_by"])} if row["kind"] == "OWNER" or row["opened_by"] else {}),
            # Agent rewrite: who is asked to clean it up, and what the person first wrote (kept, never lost)
            # What the agent last said of it: working, needs (needs you) or done; cleared when a person comments
            "agentState": row["agent_state"], "agentStateBy": row["agent_state_by"], "agentStateAt": row["agent_state_at"],
            "rewriteFor": row["rewrite_for"], "original": json.loads(row["original"]) if row["original"] else None,
        }

    def get(self, ticket_id):
        row = self.db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if row is None:
            raise NotFound(f"no ticket #{ticket_id}")
        return self._shape(row)

    def all(self):
        return [self._shape(r) for r in self.db.execute("SELECT * FROM tickets ORDER BY id").fetchall()]

    def create(self, body, who=None):
        kind = norm_kind(clean_text(body.get("kind"), "kind"))
        title = clean_text(body.get("title"), "title")
        lines = body.get("lines", [])
        if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
            raise BadRequest("lines must be a list of text")
        split = [part for line in lines for part in line.split("\n")]
        sender = body.get("from") or ""
        if not isinstance(sender, str):
            raise BadRequest("from must be text")
        group = clean_group(body.get("group"))
        agent_id = who.id if who and who.kind == "agent" else None
        if not sender.strip() and agent_id:
            sender = who.name
        assignee = self.clean_assignee(body.get("assignee"))
        with self.db:
            cur = self.db.execute(
                "INSERT INTO tickets (kind, title, lines, sender, created_at, grp, agent_id, assignee) VALUES (?,?,?,?,?,?,?,?)",
                (kind, title, json.dumps(split, ensure_ascii=False), sender.strip(), now(), group, agent_id, assignee),
            )
        return self.get(cur.lastrowid)

    def open(self, body, person=None):
        """A ticket a person opens for an agent: it starts on the tray like any new ticket (the owner, #72),
        the message its first comment."""
        to = clean_text(body.get("to"), "to")
        title = clean_text(body.get("title"), "title")
        uploads = self._check_uploads(file_ids(body))
        # The message is optional (the owner, 2026-11-11): a title alone is a request. The first comment is still
        # written, empty if need be, because it is what reaches the agent's inbox.
        text = clean_text(body.get("text"), "message", empty_ok=True)
        group = clean_group(body.get("group"))
        assignee = self.clean_assignee(body.get("assignee"))
        # Its kind is the person's pick on the ticket (a request to an agent unless they say urgent, ask...)
        kind = norm_kind(body.get("kind"), "OWNER", owner_ok=True)
        mentions = self.clean_mentions(body.get("mentions"))
        rewrite_for = original = None
        if body.get("rewrite"):
            rewrite_for = self._rewrite_target(assignee, to)
            original = json.dumps({"title": title, "text": text, "kind": kind, "group": group or ""}, ensure_ascii=False)
        with self.db:
            cur = self.db.execute(
                "INSERT INTO tickets (kind, title, lines, sender, created_at, state, opened_by, grp, assignee, rewrite_for, original)"
                " VALUES (?,?,'[]',?,?,'tray',?,?,?,?,?)",
                (kind, title, to, now(), person, group, assignee, rewrite_for, original),
            )
            note = self.db.execute(
                "INSERT INTO comments (ticket_id, author, text, created_at, person) VALUES (?,'owner',?,?,?)",
                (cur.lastrowid, text, now(), person),
            )
            self._attach(uploads, cur.lastrowid, note.lastrowid)
            self._add_mentions(cur.lastrowid, note.lastrowid, mentions, f"person:{person}" if person else "person:", text)
        return self.get(cur.lastrowid)

    @staticmethod
    def _rewrite_target(assignee, sender):
        """Who rewrites a ticket: the agent it is assigned to, else the agent it is for, else clinic-main."""
        if assignee and assignee.startswith("agent:"):
            return assignee.split(":", 1)[1]
        return sender or "clinic-main"

    def ask_rewrite(self, ticket_id):
        """A person asks an agent to rewrite a ticket; what is on it now is kept as the original (the first one stays)."""
        t = self.get(ticket_id)
        target = self._rewrite_target((t["assignee"] or {}).get("id"), t["from"] if t.get("openedBy") else "")
        first = next((c for c in t["comments"] if c["author"] == "owner"), None) if t.get("openedBy") else None
        original = t["original"] or {"title": t["title"], "text": "\n".join(t["lines"]) or (first["text"] if first else ""),
                                     "kind": t["kind"], "group": t["group"]}
        with self.db:
            self.db.execute("UPDATE tickets SET rewrite_for = ?, original = ? WHERE id = ?",
                            (target, json.dumps(original, ensure_ascii=False), ticket_id))
        return self.get(ticket_id)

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
        pos = ticket["pos"]
        if "pos" in body:  # its place in its grid column (the owner's order)
            pos = body["pos"]
            if pos is not None and (not isinstance(pos, (int, float)) or isinstance(pos, bool) or not math.isfinite(pos)):
                raise BadRequest("pos must be a number")
        if state == "desk" and (x is None or y is None):
            raise BadRequest("a ticket on the desk needs x and y")
        z = ticket["z"]
        if body.get("front"):
            z = self.db.execute("SELECT COALESCE(MAX(z), 0) + 1 FROM tickets").fetchone()[0]
        group = clean_group(body["group"]) if "group" in body else ticket["group"] or None
        before = (ticket["assignee"] or {}).get("id")
        assignee = self.clean_assignee(body["assignee"]) if "assignee" in body else before
        # Assigned to an agent: it reaches that agent's inbox until it answers or acks
        pending = 1 if assignee != before and (assignee or "").startswith("agent:") else int(ticket["assignPending"] and assignee == before)
        if body.get("rewrite") and not ticket["rewriteFor"]:
            self.ask_rewrite(ticket_id)
        elif body.get("rewrite") is False:
            with self.db:
                self.db.execute("UPDATE tickets SET rewrite_for = NULL WHERE id = ?", (ticket_id,))
        trashed = ticket["trashedAt"]
        if state == "trash" and ticket["state"] != "trash":
            trashed = now()
        elif state != "trash":
            trashed = None
        with self.db:
            self.db.execute(
                "UPDATE tickets SET state=?, x=?, y=?, z=?, trashed_at=?, grp=?, assignee=?, assign_pending=?, pos=? WHERE id=?",
                (state, x, y, z, trashed, group, assignee, pending, pos, ticket_id),
            )
        return self.get(ticket_id)

    def rewrite(self, ticket_id, body):
        """An agent rewrites a ticket's title and lines (a tracker ticking its parts, or a rewrite the person asked
        for), and its kind and group if given; place and chat stay, and a rewrite request is done."""
        t = self.get(ticket_id)
        if "title" in body:
            title = clean_text(body.get("title"), "title")
            lines = body.get("lines", [])
            if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
                raise BadRequest("lines must be a list of text")
            split = [part for line in lines for part in line.split("\n")]
        else:  # only the kind or the group changes: the title and lines stay as they are
            title, split = t["title"], t["lines"]
        kind = norm_kind(body.get("kind"), t["kind"], owner_ok=True)
        group = clean_group(body["group"]) if "group" in body else t["group"] or None
        with self.db:
            self.db.execute("UPDATE tickets SET title=?, lines=?, kind=?, grp=?, rewrite_for=NULL WHERE id=?",
                            (title, json.dumps(split, ensure_ascii=False), kind, group, ticket_id))
        return self.get(ticket_id)

    def delete(self, ticket_id):
        self.get(ticket_id)
        with self.db:
            self.db.execute("DELETE FROM tickets WHERE id = ?", (ticket_id,))
        shutil.rmtree(DATA / "files" / str(ticket_id), ignore_errors=True)  # its attachments go with it

    def comment(self, ticket_id, body, person=None):
        self.get(ticket_id)
        uploads = self._check_uploads(file_ids(body))
        text = clean_text(body.get("text"), "comment", empty_ok=bool(uploads))
        mentions = self.clean_mentions(body.get("mentions"))
        with self.db:
            cur = self.db.execute(
                "INSERT INTO comments (ticket_id, author, text, created_at, person) VALUES (?,'owner',?,?,?)",
                (ticket_id, text, now(), person),
            )
            self._attach(uploads, ticket_id, cur.lastrowid)
            self._add_mentions(ticket_id, cur.lastrowid, mentions, f"person:{person}" if person else "person:", text)
            # A person's word answers whatever the agent said of it ("needs you", "done"): it is theirs to act on again
            self.db.execute("UPDATE tickets SET agent_state = NULL WHERE id = ?", (ticket_id,))
        return self.get(ticket_id)

    def reads(self, person):
        """What a person has read: {"started": whether their reads are kept here yet, "seen": {ticket id: replies seen}}."""
        key = person or ""
        started = self.db.execute("SELECT 1 FROM reads_started WHERE person = ?", (key,)).fetchone() is not None
        seen = {str(r["ticket_id"]): r["seen"] for r in self.db.execute("SELECT * FROM reads WHERE person = ?", (key,))}
        return {"started": started, "seen": seen}

    def mark_reads(self, person, seen):
        """{ticket id: replies seen}; a count only grows (another device may have read further)."""
        if not isinstance(seen, dict) or len(seen) > 5000:
            raise BadRequest("seen must be an object of ticket id: count")
        key = person or ""
        known = {r[0] for r in self.db.execute("SELECT id FROM tickets")}
        rows = []
        for tid, n in seen.items():
            if not str(tid).isdecimal() or not isinstance(n, int) or isinstance(n, bool) or n < 0:
                raise BadRequest("seen must be an object of ticket id: count")
            if int(tid) in known:
                rows.append((key, int(tid), n))
        with self.db:
            self.db.executemany("INSERT INTO reads (person, ticket_id, seen) VALUES (?,?,?) "
                                "ON CONFLICT(person, ticket_id) DO UPDATE SET seen = MAX(seen, excluded.seen)", rows)
            self.db.execute("INSERT OR IGNORE INTO reads_started (person) VALUES (?)", (key,))
        return {str(t): self.db.execute("SELECT seen FROM reads WHERE person = ? AND ticket_id = ?", (key, t)).fetchone()[0]
                for _, t, _ in rows}

    # ── Notifications (#273): a person's mentions, newest first, read or not, the same on every device ──
    NOTIFICATIONS_SHOWN = 50

    def notifications(self, person):
        """{"items": [...], "unread": n, "total": n}: the mentions of person:<id> by others, newest first: every unread
        one, then the latest read ones up to 50 in all; total counts them all."""
        if not person:
            return {"items": [], "unread": 0, "total": 0}
        member = f"person:{person}"
        where = "m.member = ? AND m.by != ? AND m.comment_id IS NOT NULL"  # never your own @ of yourself
        unread, total = self.db.execute(f"SELECT COUNT(*) FILTER (WHERE m.read_at IS NULL), COUNT(*) FROM mentions m"
                                        f" JOIN tickets t ON t.id = m.ticket_id JOIN comments c ON c.id = m.comment_id"
                                        f" WHERE {where}", (member, member)).fetchone()
        rows = self.db.execute(
            f"SELECT m.id, m.ticket_id, m.comment_id, m.by, m.created_at, m.read_at, t.title, t.kind, t.state,"
            f" c.text, c.author, c.agent_id FROM mentions m JOIN tickets t ON t.id = m.ticket_id"
            f" JOIN comments c ON c.id = m.comment_id WHERE {where} AND (m.read_at IS NULL OR m.id IN"
            f" (SELECT m.id FROM mentions m WHERE {where} ORDER BY m.created_at DESC, m.id DESC LIMIT ?))"
            f" ORDER BY m.created_at DESC, m.id DESC",
            (member, member, member, member, self.NOTIFICATIONS_SHOWN)).fetchall()
        handles = [person] + ([people.get(person)["name"].split()[0]] if people.get(person) else [])
        return {"items": [self._notification(r, handles) for r in rows], "unread": unread or 0, "total": total}

    def _notification(self, r, handles):
        kind, _, key = r["by"].partition(":")
        if kind == "agent":
            by = {"kind": "agent", "name": key or self._agent_name(r["agent_id"]) or "An agent"}
        else:
            writer = self._who(key or None)
            by = {"kind": "person", "id": writer["person"], "name": writer["name"] or "Someone"}
        return {"id": r["id"], "ticketId": r["ticket_id"], "commentId": r["comment_id"], "title": r["title"],
                "ticketKind": r["kind"], "trashed": r["state"] == "trash", "by": by, "createdAt": r["created_at"],
                "read": r["read_at"] is not None, "excerpt": excerpt(r["text"] or r["title"], handles)}

    def mark_notifications(self, person, body):
        """{"ids": [...]} or {"all": true}: read for this person. Answers the ids newly marked."""
        if not person:
            return []
        member = f"person:{person}"
        if body.get("all") is True:
            ids = [r[0] for r in self.db.execute("SELECT id FROM mentions WHERE member = ? AND by != ? AND read_at IS NULL",
                                                 (member, member))]
        else:
            ids = body.get("ids")
            if not isinstance(ids, list) or len(ids) > 1000 or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
                raise BadRequest("ids must be a list of notification ids, or all: true")
            if ids:
                marks = ",".join("?" * len(ids))
                ids = [r[0] for r in self.db.execute(
                    f"SELECT id FROM mentions WHERE member = ? AND read_at IS NULL AND id IN ({marks})", (member, *ids))]
        if ids:
            marks = ",".join("?" * len(ids))
            with self.db:
                self.db.execute(f"UPDATE mentions SET read_at = ? WHERE id IN ({marks})", (now(), *ids))
        return ids

    def set_agent_state(self, ticket_id, state, by):
        self.get(ticket_id)
        with self.db:
            self.db.execute("UPDATE tickets SET agent_state = ?, agent_state_by = ?, agent_state_at = ? WHERE id = ?",
                            (state, by, now(), ticket_id))
        return self.get(ticket_id)

    @staticmethod
    def actor_names(who):
        """The agent names a caller answers to: its --from session and its account's name (none: "this PC" with no
        --from, which sees and handles everything, as before accounts)."""
        if who is None or who.kind != "agent":
            return set()
        names = {who.session} if who.session and who.session != "this PC" else set()
        if who.id is not None:
            names.add(who.name)
        return names

    def mine(self, ticket, who):
        """A ticket is an agent's own when it printed it (its --from name, or its session account), or it is
        assigned to it. A caller with no name owns them all, as before accounts."""
        names = self.actor_names(who)
        if not names:
            return True
        return ticket["from"] in names or (ticket["assignee"] or {}).get("id") in {f"agent:{n}" for n in names} \
            or (who.id is not None and ticket["agentId"] == who.id and self.is_session(who))

    def is_session(self, who):
        row = self.db.execute("SELECT kind FROM agents WHERE id = ?", (who.id,)).fetchone() if who.id else None
        return bool(row) and row["kind"] == "session"

    def handle(self, ticket_id, who, rewrite_too=False, up_to=None):
        """A reply or ack by an agent: its own mentions on the ticket are handled; the owner's comments too when the
        ticket is its own (an agent that was only mentioned leaves them for the ticket's agent)."""
        names = self.actor_names(who)
        t = self.get(ticket_id)
        mentioned = False
        if names:
            members = [f"agent:{n}" for n in names]
            marks = ",".join("?" * len(members))
            mentioned = self.db.execute(f"SELECT 1 FROM mentions WHERE ticket_id = ? AND handled = 0 AND member IN ({marks})",
                                        [ticket_id, *members]).fetchone() is not None
            with self.db:
                self.db.execute(f"UPDATE mentions SET handled = 1 WHERE ticket_id = ? AND member IN ({marks})"
                                + (" AND (comment_id IS NULL OR comment_id <= ?)" if up_to is not None else ""),
                                [ticket_id, *members] + ([up_to] if up_to is not None else []))
        # Only mentioned on another agent's ticket: the owner's comments stay waiting for that agent
        if not mentioned or self.mine(t, who) or (t["rewriteFor"] and t["rewriteFor"] in names):
            return self.mark_handled(ticket_id, rewrite_too=rewrite_too, up_to=up_to)
        return self.get(ticket_id)

    def mark_handled(self, ticket_id, rewrite_too=False, up_to=None):
        """The owner's comments handled — only up to the comment id `up_to` when given: the newest the agent was shown.
        A comment that came after it stays unhandled, so the agent's inbox still wakes for it (2026-11-15: a reply
        marked a comment handled that the agent had never read, and it was missed)."""
        self.get(ticket_id)
        if rewrite_too:  # ack: handled, a rewrite request included (a reply alone leaves it waiting for the update)
            with self.db:
                self.db.execute("UPDATE tickets SET rewrite_for = NULL WHERE id = ?", (ticket_id,))
        with self.db:
            if up_to is None:
                self.db.execute(
                    "UPDATE comments SET handled = 1 WHERE ticket_id = ? AND author = 'owner' AND handled = 0",
                    (ticket_id,),
                )
            else:
                self.db.execute(
                    "UPDATE comments SET handled = 1 WHERE ticket_id = ? AND author = 'owner' AND handled = 0 AND id <= ?",
                    (ticket_id, up_to),
                )
            self.db.execute("UPDATE tickets SET assign_pending = 0 WHERE id = ?", (ticket_id,))
        return self.get(ticket_id)

    def reply(self, ticket_id, body, who=None):
        self.get(ticket_id)
        uploads = self._check_uploads(file_ids(body))
        text = clean_text(body.get("text"), "reply", empty_ok=bool(uploads))
        mentions = self.clean_mentions(body.get("mentions"))
        self.handle(ticket_id, who, up_to=seen_up_to(body))
        with self.db:
            cur = self.db.execute(
                "INSERT INTO comments (ticket_id, author, text, created_at, handled, agent_id) VALUES (?,'agent',?,?,1,?)",
                (ticket_id, text, now(), who.id if who and who.kind == "agent" else None),
            )
            self._attach(uploads, ticket_id, cur.lastrowid)
            by = who.session if who and who.kind == "agent" else ""
            self._add_mentions(ticket_id, cur.lastrowid, mentions, f"agent:{by}", text)
        return self.get(ticket_id)

    # ── Question forms (#155): an agent asks (like AskUserQuestion), a person answers once from the page ──
    def ask(self, ticket_id, body, who=None):
        """An agent's question set on a ticket: a comment of kind 'ask'. Answers its comment id."""
        self.get(ticket_id)
        questions = clean_questions(body.get("questions"))
        with self.db:
            cur = self.db.execute(
                "INSERT INTO comments (ticket_id, author, text, created_at, handled, agent_id, kind, data)"
                " VALUES (?,'agent',?,?,1,?,'ask',?)",
                (ticket_id, ask_text(questions), now(), who.id if who and who.kind == "agent" else None,
                 json.dumps({"questions": questions}, ensure_ascii=False)),
            )
        return cur.lastrowid

    def _ask_row(self, ask_id):
        row = self.db.execute("SELECT * FROM comments WHERE id = ? AND kind = 'ask'", (ask_id,)).fetchone()
        if row is None:
            raise NotFound(f"no question form {ask_id}")
        return row

    def answer_of(self, ask_id, reveal=False):
        """An ask's ticket and its answer as the thread shows it (None while it waits); reveal: a code in clear."""
        ask = self._ask_row(ask_id)
        row = self.db.execute("SELECT id FROM comments WHERE ask_id = ?", (ask_id,)).fetchone()
        if row is None:
            return ask["ticket_id"], None
        return ask["ticket_id"], next(c for c in self._comments(ask["ticket_id"], reveal=reveal) if c["id"] == row["id"])

    def answer(self, ticket_id, ask_id, body, person=None):
        """A person answers a question form, once: an owner comment of kind 'answer' (it reaches the agent's inbox
        like any comment), its text readable, its data the answers."""
        ask = self._ask_row(ask_id)
        if ask["ticket_id"] != ticket_id:
            raise NotFound(f"no question form {ask_id} on ticket #{ticket_id}")
        if self.db.execute("SELECT 1 FROM comments WHERE ask_id = ?", (ask_id,)).fetchone():
            raise BadRequest("these questions are already answered: write a comment to change an answer")
        questions = json.loads(ask["data"])["questions"]
        answers = clean_answers(body.get("answers"), questions)
        with self.db:
            self.db.execute(
                "INSERT INTO comments (ticket_id, author, text, created_at, person, kind, data, ask_id)"
                " VALUES (?,'owner',?,?,?,'answer',?,?)",
                (ticket_id, answer_text(ask_id, mask_codes(answers)), now(), person,
                 json.dumps({"answers": answers}, ensure_ascii=False), ask_id),
            )
            self.db.execute("UPDATE tickets SET agent_state = NULL WHERE id = ?", (ticket_id,))
        return self.get(ticket_id)

    def inbox(self, sender=None, who=None, reveal=False):
        """What an agent must answer. With a name (its --from, or its session account): the owner's unhandled
        comments on its own tickets (printed by it or assigned to it), tickets newly assigned to it, rewrites asked
        of it, and every ticket or comment that mentions it. Each ticket says which comments are for it
        (pendingForYou). With no name ("this PC" with no --from): everyone's, as before accounts."""
        unhandled = """EXISTS (SELECT 1 FROM comments c
                       WHERE c.ticket_id = t.id AND c.author = 'owner' AND c.handled = 0)"""
        names = set(filter(None, {sender})) | self.actor_names(who)
        if not names:
            rows = self.db.execute(f"SELECT * FROM tickets t WHERE {unhandled} OR t.assign_pending = 1"
                                   " OR t.rewrite_for IS NOT NULL ORDER BY t.id").fetchall()
            return [self._shape(r, reveal) for r in rows]
        plain = sorted(names)
        members = [f"agent:{n}" for n in plain]
        marks = ",".join("?" * len(plain))
        own = f"(t.sender IN ({marks}) OR t.assignee IN ({marks})"
        args = [*plain, *members]
        session_id = who.id if who is not None and who.kind == "agent" and who.id is not None and self.is_session(who) else None
        if session_id is not None:
            own += " OR t.agent_id = ?"
            args.append(session_id)
        own += ")"
        query = (f"({unhandled} AND {own}) OR (t.assign_pending = 1 AND t.assignee IN ({marks}))"
                 f" OR t.rewrite_for IN ({marks})"
                 f" OR EXISTS (SELECT 1 FROM mentions m WHERE m.ticket_id = t.id AND m.handled = 0 AND m.member IN ({marks}))")
        args += [*members, *plain, *members]
        out = []
        for r in self.db.execute(f"SELECT * FROM tickets t WHERE {query} ORDER BY t.id", args).fetchall():
            t = self._shape(r, reveal)
            mine = t["from"] in names or (t["assignee"] or {}).get("id") in members \
                or (session_id is not None and t["agentId"] == session_id)
            mentioned = {m["commentId"] for m in t["mentions"] if m["id"] in members and not m["handled"]}
            t["pendingForYou"] = [c["id"] for c in t["comments"]
                                  if c["id"] in mentioned or (mine and c["author"] == "owner" and not c["handled"])]
            t["mentionedYou"] = bool(mentioned)
            out.append(t)
        return out

    # ── Agents: join requests, tokens, roles ──
    def agent_by_token(self, token):
        row = self.db.execute("SELECT * FROM agents WHERE token_hash = ? AND revoked = 0", (hash_secret(token),)).fetchone()
        return row

    def touch_agent(self, row, host=None):
        """Last seen (written at most once a minute) and the PC it was last heard from, when it changes."""
        if row["last_seen"] and row["last_seen"][:16] == now()[:16] and (not host or host == row["host"]):
            return
        self.db.execute("UPDATE agents SET last_seen = ?, host = COALESCE(?, host) WHERE id = ?", (now(), host, row["id"]))
        self.db.commit()

    # ── Names the owner gives (#313, #314): a PC by its hostname, a session or agent, a person ──
    def labels(self):
        out = {"host": {}, "session": {}, "person": {}}
        for r in self.db.execute("SELECT kind, key, label FROM labels"):
            out[r["kind"]][r["key"]] = r["label"]
        return out

    def set_label(self, body):
        kind = body.get("kind")
        if kind not in ("host", "session", "person"):
            raise BadRequest("kind must be host, session or person")
        key = clean_text(body.get("key"), "key")
        label = clean_text(body.get("label"), "label", empty_ok=True)
        if len(key) > 60 or len(label) > 60 or any(unicodedata.category(c)[0] == "C" for c in key + label):
            raise BadRequest("key and label must be at most 60 characters, with no control characters")
        if kind == "person" and not people.get(key):
            raise NotFound("no such person")
        with self.db:
            if label and label != key:
                self.db.execute("INSERT INTO labels (kind, key, label) VALUES (?,?,?) "
                                "ON CONFLICT(kind, key) DO UPDATE SET label = excluded.label", (kind, key, label))
            else:  # empty (or the name itself): back to the real name
                self.db.execute("DELETE FROM labels WHERE kind = ? AND key = ?", (kind, key))
        return {"kind": kind, "key": key, "label": label if label != key else ""}

    @staticmethod
    def _agent(row):
        return {"id": row["id"], "name": row["name"], "role": row["role"], "machine": row["machine"],
                "createdAt": row["created_at"], "lastSeen": row["last_seen"], "revoked": bool(row["revoked"]),
                "joined": row["token_hash"] is not None, "kind": row["kind"], "host": row["host"]}

    def agents(self):
        return [self._agent(r) for r in self.db.execute("SELECT * FROM agents ORDER BY name")]

    @staticmethod
    def clean_name(value, what="name"):
        name = clean_text(value, what)
        if len(name) > 60 or any(unicodedata.category(c)[0] == "C" for c in name) or ":" in name:
            raise BadRequest(f"{what} must be at most 60 characters, with no ':' or control characters")
        return name

    @staticmethod
    def clean_role(value):
        if value not in ROLES:
            raise BadRequest("role must be one of " + ", ".join(ROLES))
        return value

    def _expire_joins(self):
        cutoff = datetime.now(timezone.utc).timestamp() - JOIN_HOURS * 3600
        for r in self.db.execute("SELECT id, created_at FROM joins WHERE status = 'pending'").fetchall():
            if datetime.fromisoformat(r["created_at"]).timestamp() < cutoff:
                self.db.execute("UPDATE joins SET status = 'refused', decided_at = ? WHERE id = ?", (now(), r["id"]))
        self.db.commit()

    def ask_join(self, body):
        """An agent asks to join (no login): answered with the request's id and a secret to poll with."""
        self._expire_joins()
        name = self.clean_name(body.get("name"))
        machine = clean_text(body.get("machine"), "machine", empty_ok=True)[:80]
        note = clean_text(body.get("note"), "note", empty_ok=True)[:300]
        kind = body.get("kind") or "machine"
        if kind not in ("machine", "session"):
            raise BadRequest("kind must be machine or session")
        taken = self.db.execute("SELECT * FROM agents WHERE name = ? AND revoked = 0", (name,)).fetchone()
        # A session may ask for its token under a name it used before accounts (an account with no token yet)
        if taken and not (kind == "session" and taken["token_hash"] is None):
            raise BadRequest(f"an agent called {name!r} is already on the desk: pick another --name")
        if self.db.execute("SELECT COUNT(*) FROM joins WHERE status = 'pending'").fetchone()[0] >= MAX_PENDING_JOINS:
            raise BadRequest("too many join requests are waiting: ask the owner to answer them first")
        secret = secrets.token_urlsafe(24)
        with self.db:
            # Asking again under the same name replaces the request still waiting (its secret may be lost)
            self.db.execute("UPDATE joins SET status = 'refused', decided_at = ? WHERE name = ? AND status = 'pending'",
                            (now(), name))
            cur = self.db.execute("INSERT INTO joins (name, machine, note, secret_hash, created_at, kind) VALUES (?,?,?,?,?,?)",
                                  (name, machine, note, hash_secret(secret), now(), kind))
        return {"id": cur.lastrowid, "secret": secret, "status": "pending"}

    def poll_join(self, join_id, secret):
        """The asker checks its request. Accepted: the token, this once; it is never shown again."""
        row = self.db.execute("SELECT * FROM joins WHERE id = ?", (join_id,)).fetchone()
        if row is None or not isinstance(secret, str) or not secrets.compare_digest(row["secret_hash"], hash_secret(secret)):
            raise NotFound("no such join request")
        if row["status"] != "accepted":
            return {"status": row["status"]}
        token = "td_" + secrets.token_urlsafe(32)
        with self.db:
            self.db.execute("UPDATE agents SET token_hash = ?, revoked = 0 WHERE id = ?", (hash_secret(token), row["agent_id"]))
            self.db.execute("UPDATE joins SET status = 'delivered' WHERE id = ?", (join_id,))
        agent = self.db.execute("SELECT * FROM agents WHERE id = ?", (row["agent_id"],)).fetchone()
        return {"status": "accepted", "token": token, "agent": self._agent(agent)}

    def joins(self):
        self._expire_joins()
        return [{"id": r["id"], "name": r["name"], "machine": r["machine"], "note": r["note"], "createdAt": r["created_at"],
                 "kind": r["kind"]}
                for r in self.db.execute("SELECT * FROM joins WHERE status = 'pending' ORDER BY id")]

    def answer_join(self, join_id, body):
        row = self.db.execute("SELECT * FROM joins WHERE id = ? AND status = 'pending'", (join_id,)).fetchone()
        if row is None:
            raise NotFound("no such waiting join request")
        if not body.get("accept"):
            with self.db:
                self.db.execute("UPDATE joins SET status = 'refused', decided_at = ? WHERE id = ?", (now(), join_id))
            return None
        name = self.clean_name(body.get("name") or row["name"])
        old = self.db.execute("SELECT * FROM agents WHERE name = ?", (name,)).fetchone()
        reuse = old and not old["revoked"] and row["kind"] == "session" and old["token_hash"] is None
        if old and not old["revoked"] and not reuse:
            raise BadRequest(f"an agent called {name!r} is already on the desk")
        # A name used before accounts keeps its role unless the owner picks one
        role = self.clean_role(body.get("role") or (old["role"] if reuse else AGENT_DEFAULT_ROLE))
        with self.db:
            if old:  # a revoked agent of that name comes back with a new token (or a session takes its old name's)
                self.db.execute("UPDATE agents SET role = ?, machine = ?, token_hash = NULL, revoked = 0, kind = ? WHERE id = ?",
                                (role, row["machine"], row["kind"], old["id"]))
                agent_id = old["id"]
            else:
                agent_id = self.db.execute("INSERT INTO agents (name, role, machine, created_at, kind) VALUES (?,?,?,?,?)",
                                           (name, role, row["machine"], now(), row["kind"])).lastrowid
            self.db.execute("UPDATE joins SET status = 'accepted', role = ?, agent_id = ?, decided_at = ? WHERE id = ?",
                            (role, agent_id, now(), join_id))
        return self._agent(self.db.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone())

    def add_agent(self, body):
        """The owner adds an agent himself (e.g. for this PC's agents): its token is answered once."""
        name = self.clean_name(body.get("name"))
        role = self.clean_role(body.get("role") or AGENT_DEFAULT_ROLE)
        machine = clean_text(body.get("machine"), "machine", empty_ok=True)[:80]
        token = "td_" + secrets.token_urlsafe(32)
        old = self.db.execute("SELECT * FROM agents WHERE name = ?", (name,)).fetchone()
        if old and not old["revoked"]:
            raise BadRequest(f"an agent called {name!r} is already on the desk")
        with self.db:
            if old:
                self.db.execute("UPDATE agents SET role = ?, machine = ?, token_hash = ?, revoked = 0 WHERE id = ?",
                                (role, machine, hash_secret(token), old["id"]))
                agent_id = old["id"]
            else:
                agent_id = self.db.execute("INSERT INTO agents (name, role, machine, token_hash, created_at) VALUES (?,?,?,?,?)",
                                           (name, role, machine, hash_secret(token), now())).lastrowid
        return {"token": token, "agent": self._agent(self.db.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone())}

    def change_agent(self, agent_id, body):
        row = self.db.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if row is None:
            raise NotFound("no such agent")
        role = self.clean_role(body["role"]) if "role" in body else row["role"]
        revoked = int(bool(body["revoked"])) if "revoked" in body else row["revoked"]
        with self.db:
            # A revoked agent's token is forgotten: coming back means joining again
            self.db.execute("UPDATE agents SET role = ?, revoked = ?, token_hash = CASE WHEN ? THEN NULL ELSE token_hash END WHERE id = ?",
                            (role, revoked, revoked, agent_id))
        return self._agent(self.db.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone())

    def remove_agent(self, agent_id):
        """The owner removes an account for good (its tickets stay, under their --from name)."""
        row = self.db.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if row is None:
            raise NotFound("no such agent")
        with self.db:
            self.db.execute("DELETE FROM joins WHERE agent_id = ? OR name = ?", (agent_id, row["name"]))
            self.db.execute("DELETE FROM mentions WHERE member = ?", (f"agent:{row['name']}",))
            self.db.execute("DELETE FROM presence WHERE agent = ?", (row["name"],))
            self.db.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
        return row["name"]

    def person_role(self, person):
        if person.get("owner"):
            return "all"
        row = self.db.execute("SELECT role FROM roles WHERE member = ?", (f"person:{person['id']}",)).fetchone()
        return row["role"] if row else PEOPLE_DEFAULT_ROLE

    def set_person_role(self, person_id, body):
        person = people.get(person_id)
        if person is None:
            raise NotFound("no such person")
        if person.get("owner"):
            raise BadRequest("the owner always manages all tickets")
        role = self.clean_role(body.get("role"))
        with self.db:
            self.db.execute("INSERT INTO roles (member, role) VALUES (?, ?) ON CONFLICT(member) DO UPDATE SET role = excluded.role",
                            (f"person:{person_id}", role))
        return {"id": person_id, "role": role}


class Hub:
    """The open pages' sockets (each with who is looking), and a signal for agents waiting on comments."""

    def __init__(self):
        self.sockets = {}
        self.comment_signal = asyncio.Event()
        self.last_presence = None

    async def publish(self, message):
        data = json.dumps(message, ensure_ascii=False)
        sockets = list(self.sockets)
        results = await asyncio.gather(
            *(asyncio.wait_for(ws.send_str(data), 5) for ws in sockets), return_exceptions=True
        )
        failed = [ws for ws, result in zip(sockets, results) if isinstance(result, BaseException)]
        for ws in failed:
            self.sockets.pop(ws, None)
            await ws.close()
        what = message.get("id") or message.get("ticket", {}).get("id")
        log.info("pushed %s #%s to %d of %d sockets", message["type"], what, len(sockets) - len(failed), len(sockets))

    def comment_arrived(self):
        self.comment_signal.set()
        self.comment_signal = asyncio.Event()

    async def publish_to(self, person, message):
        """Only to the pages of one person (their read marks)."""
        data = json.dumps(message, ensure_ascii=False)
        for ws in [w for w, p in self.sockets.items() if p == person]:
            try:
                await asyncio.wait_for(ws.send_str(data), 5)
            except (asyncio.TimeoutError, ConnectionError, RuntimeError):
                self.sockets.pop(ws, None)

    async def push_presence(self, force=False):
        """The online board to every page, when it changed."""
        board = presence.board()
        data = json.dumps(board, sort_keys=True)
        if force or data != self.last_presence:
            self.last_presence = data
            await self.publish({"type": "presence", **board})


class Presence:
    """Who is around: people with the page open (in memory), and agent sessions (an agent's --from name) with the
    time they were last heard from, whether they are waiting on their inbox, and the ticket they are working on.
    The sessions are kept in the database too, so a restart doesn't empty the board. "Working on" lasts until the
    agent says idle, done or needs-you, or the ticket goes to the trash: a busy agent can be quiet for an hour."""

    def __init__(self):
        self.sessions = {}
        self.written = {}

    def load(self):
        """From the database (at start, and after accounts change who a session is under); waits in flight are kept."""
        old, self.sessions = self.sessions, {}
        for r in desk.db.execute("SELECT * FROM presence"):
            key = (r["agent"], r["session"])
            self.sessions[key] = {"agent": r["agent"], "session": r["session"], "last": r["last"],
                                  "host": r["host"], "parent": r["parent"],
                                  "waiting": old.get(key, {}).get("waiting", 0),
                                  "working": json.loads(r["working"]) if r["working"] else None}

    def _save(self, entry, force=True):
        key = (entry["agent"], entry["session"])
        if not force and entry["last"] - self.written.get(key, 0) < SEEN_WRITE_SECONDS:
            return
        self.written[key] = entry["last"]
        with desk.db:
            desk.db.execute("INSERT INTO presence (agent, session, last, working, host, parent) VALUES (?,?,?,?,?,?) "
                            "ON CONFLICT(agent, session) DO UPDATE SET last = excluded.last, working = excluded.working, "
                            "host = excluded.host, parent = excluded.parent",
                            (entry["agent"], entry["session"], entry["last"],
                             json.dumps(entry["working"], ensure_ascii=False) if entry["working"] else None,
                             entry["host"], entry["parent"]))

    def _get(self, who):
        key = (who.name, who.session)
        if key not in self.sessions:
            self.sessions[key] = {"agent": who.name, "session": who.session, "last": 0.0, "waiting": 0, "working": None,
                                  "host": None, "parent": None}
        return self.sessions[key]

    def seen(self, who):
        """Returns True when this session has just come online (or moved to another PC, or another session runs it).
        An older client sends no PC: the one last heard is kept."""
        entry = self._get(who)
        stamp = datetime.now(timezone.utc).timestamp()
        came = stamp - entry["last"] > ONLINE_SECONDS and not entry["waiting"]
        moved = (who.host and who.host != entry["host"]) or (who.parent and who.parent != entry["parent"])
        entry["host"] = who.host or entry["host"]
        entry["parent"] = who.parent or entry["parent"]
        entry["last"] = stamp
        self._save(entry, force=bool(came or moved))
        return bool(came or moved)
        return came

    def waiting(self, who, delta):
        entry = self._get(who)
        entry["waiting"] = max(0, entry["waiting"] + delta)
        entry["last"] = datetime.now(timezone.utc).timestamp()
        self._save(entry, force=False)

    def work(self, who, ticket_id, note):
        entry = self._get(who)
        entry["working"] = {"ticket": ticket_id, "note": note, "since": now()}
        entry["last"] = datetime.now(timezone.utc).timestamp()
        self._save(entry)

    def idle(self, who):
        entry = self._get(who)
        entry["working"] = None
        self._save(entry)

    def drop_ticket(self, ticket_id):
        for entry in self.sessions.values():
            if entry["working"] and entry["working"]["ticket"] == ticket_id:
                entry["working"] = None
                self._save(entry)

    def board(self):
        stamp = datetime.now(timezone.utc).timestamp()
        agents = []
        for key, e in list(self.sessions.items()):
            age = stamp - e["last"]
            if age > 86400 and not e["waiting"] and not e["working"]:
                del self.sessions[key]  # a day without a word and nothing in hand: off the board
                with desk.db:
                    desk.db.execute("DELETE FROM presence WHERE agent = ? AND session = ?", key)
                continue
            agents.append({"agent": e["agent"], "session": e["session"], "online": bool(e["waiting"]) or age <= ONLINE_SECONDS,
                           "waiting": bool(e["waiting"]), "lastSeen": datetime.fromtimestamp(e["last"], timezone.utc).isoformat(timespec="seconds"),
                           "working": e["working"], "host": e["host"],
                           # the session that runs it: told by the client, else the account it acts under
                           "parent": e["parent"] or (e["agent"] if e["agent"] not in ("this PC", e["session"]) else None)})
        agents.sort(key=lambda a: (not a["online"], a["session"].lower()))
        online = sorted({p for p in hub.sockets.values() if p})
        return {"people": online, "agents": agents}


presence = Presence()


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
    return LOCAL_HOSTS | {public_hostname()} | EXTRA_HOSTNAMES


def allowed_origins():
    return {"http://" + host for host in LOCAL_HOSTS} | {"https://" + h for h in {public_hostname()} | EXTRA_HOSTNAMES}


def json_response(payload, status=200):
    return web.json_response(payload, status=status, dumps=lambda v: json.dumps(v, ensure_ascii=False),
                             headers={"Cache-Control": "no-store"})


# ── Local-only guards ─────────────────────────────────────────────────
# 127.0.0.1 alone doesn't stop a web page in the owner's browser from
# calling us, and comment text is read by agents as the owner's words.

def through_tunnel(request):
    return request.host not in LOCAL_HOSTS or any(name in request.headers for name in TUNNEL_HEADERS)


def header_name(request, header):
    raw = request.headers.get(header, "").strip()
    return raw[:60] if raw and not any(unicodedata.category(c)[0] == "C" for c in raw) else None


def session_name(request):
    """An agent session's --from name, sent by the ticket command, for the online board."""
    return header_name(request, "X-Ticket-From")


def client_place(request):
    """Where an agent's call comes from (#313): its PC's hostname (X-Desk-Host) and the session that runs it
    (X-Ticket-Session, when an agent acts under another name). Older clients send neither: None."""
    return header_name(request, "X-Desk-Host"), header_name(request, "X-Ticket-Session")


def excerpt(text, handles, width=140):
    """A short line of a comment for the notifications list: around the first @mention of the person, on one line."""
    flat = " ".join(str(text).split())
    if len(flat) <= width:
        return flat
    low = flat.lower()
    at = min((i for i in (low.find("@" + h.lower()) for h in handles) if i >= 0), default=0)
    start = max(0, min(at - width // 3, len(flat) - width))
    return ("…" if start else "") + flat[start:start + width].strip() + ("…" if start + width < len(flat) else "")


def person_who(person_id):
    person = people.get(person_id) if person_id else None
    if person is None:
        return Who("person", person_id, "You", "all", owner=True)
    return Who("person", person["id"], person["name"], desk.person_role(person), owner=bool(person.get("owner")))


async def authorised(request):
    """The one login check. Every request passes here first: the page, the API, the socket, the CLI.
    Agents: a token (Authorization: Bearer td_...) opens the agents' API under /api/agent/, from anywhere
    (Cloudflare Access lets that path through; the token is the login). Asking to join needs nothing.
    From this PC (loopback, a local Host, no Cloudflare headers) nothing more is asked: it is the owner,
    and the ticket command with no token is "this PC", an agent that may do everything (as before tokens).
    Through the tunnel, the page and its API need a valid Cloudflare Access token for an allowed email."""
    if request.remote not in LOOPBACK:
        return False, "not from this machine"
    agent_path = request.path.startswith(AGENT_PREFIX)
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        if not agent_path:
            return False, "a token opens only the agents' API"
        row = desk.agent_by_token(auth[7:].strip())
        if row is None:
            return False, "unknown or revoked token"
        host, parent = client_place(request)
        who = Who("agent", row["id"], row["name"], row["role"], session=session_name(request), host=host, parent=parent)
        request["who"], request["person"] = who, None
        if presence.seen(who) and hub:
            asyncio.get_running_loop().create_task(hub.push_presence())
        desk.touch_agent(row, host)
        return True, None
    if agent_path and (request.path == AGENT_PREFIX + "join" or request.path.startswith(AGENT_PREFIX + "join/")):
        request["who"], request["person"] = None, None  # anyone may ask; the owner decides
        return True, None
    if not through_tunnel(request):
        owner = people.owner()
        request["person"] = owner["id"] if owner else None  # this PC is the owner's
        if agent_path:  # the ticket command on this PC with no token, as before tokens
            name = session_name(request)
            state, row = desk.account_state(name) if name else ("unknown", None)
            host, parent = client_place(request)
            if state == "allowed":  # a session account: its own tickets, its role
                who = Who("agent", row["id"], row["name"], row["role"], session=name, host=host, parent=parent)
                desk.touch_agent(row, host)
            elif state in ("pending", "denied", "revoked"):
                request["refusal"] = {
                    "pending": f"waiting for the owner to allow {name} (he answers in the desk's Agents panel)",
                    "denied": f"the owner did not allow {name} on the desk; ask again with: ticket join-session --name {name}",
                    "revoked": f"{name} was removed from the desk by the owner",
                }[state]
                request["who"] = Who("agent", None, name, "read", session=name)
                return True, None
            else:
                who = Who("agent", None, "this PC", "all", session=name or "this PC", host=host, parent=parent)
            if presence.seen(who) and hub:
                asyncio.get_running_loop().create_task(hub.push_presence())
        else:
            who = person_who(request["person"])
        request["who"] = who
        return True, None
    if agent_path:
        return False, "the agents' API needs a token: run ticket join"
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
    request["who"] = person_who(request["person"])
    return True, None


@web.middleware
async def guard(request, handler):
    allowed, why = await authorised(request)
    if not allowed:
        log.warning("refused %s %s through the tunnel: %s", request.method, request.path, why)
        return json_response({"error": "not signed in"}, 403)
    if request.host not in allowed_hosts():
        return json_response({"error": "wrong host"}, 403)
    who = request.get("who")
    if request.get("refusal") and not request.path.startswith(AGENT_PREFIX + "join") and request.path != AGENT_PREFIX + "whoami":
        return json_response({"error": request["refusal"]}, 403)
    if who and rank(who.role) < rank("read") and not request.path.startswith(AGENT_PREFIX + "join"):
        return json_response({"error": "no role on this desk"}, 403)
    origin = request.headers.get("Origin")
    if origin is not None and origin not in allowed_origins() and (request.method != "GET" or request.path == "/ws"):
        log.warning("refused %s %s from origin %s", request.method, request.path, origin)
        return json_response({"error": "this request can only come from the desk or the ticket command"}, 403)
    # JSON only (a plain form from another site can't send it); files come as multipart, to the upload route alone
    uploading = request.method == "POST" and request.path in ("/api/uploads", AGENT_PREFIX + "uploads") \
        and request.content_type == "multipart/form-data"
    if request.method in ("POST", "PATCH", "DELETE") and request.content_type != "application/json" and not uploading:
        return json_response({"error": "this request can only come from the desk or the ticket command"}, 403)
    try:
        return await handler(request)
    except BadRequest as e:
        return json_response({"error": str(e)}, 400)
    except NotFound as e:
        return json_response({"error": str(e)}, 404)
    except Forbidden as e:
        return json_response({"error": str(e)}, 403)


MAX_QUESTIONS, MIN_OPTIONS, MAX_OPTIONS, HEADER_MAX = 4, 2, 4, 12
# A code question ("code": true): one box for the 6-digit code from the owner's authenticator app (e.g. to approve
# a deploy); its options (0-4, e.g. "Not now") are optional. Only the agent's inbox and ask poll read the code:
# every other view (the page, the thread's text, the board) shows it masked.
CODE_DIGITS, CODE_MASK = 6, "\u2022" * 6
CODE_PATTERN = re.compile(r"[0-9]{%d}" % CODE_DIGITS)


def clean_questions(raw):
    """A question set in AskUserQuestion's shape: 1-4 questions, each a header (at most 12 signs), the question,
    multiSelect, and 2-4 options with a label and a description; or a code question ("code": true, single choice,
    0-4 options) answered with a 6-digit code. Answers it cleaned."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_QUESTIONS:
        raise BadRequest(f"questions must be a list of 1 to {MAX_QUESTIONS} questions")
    out = []
    for n, q in enumerate(raw, 1):
        if not isinstance(q, dict):
            raise BadRequest(f"question {n} must be an object")
        question = clean_text(q.get("question"), f"question {n}'s question")[:4000]
        header = clean_text(q.get("header"), f"question {n}'s header")
        if len(header) > HEADER_MAX or "\n" in header:
            raise BadRequest(f"question {n}'s header must be one line of at most {HEADER_MAX} characters")
        multi = q.get("multiSelect", False)
        if not isinstance(multi, bool):
            raise BadRequest(f"question {n}'s multiSelect must be true or false")
        code = q.get("code", False)
        if not isinstance(code, bool):
            raise BadRequest(f"question {n}'s code must be true or false")
        if code and multi:
            raise BadRequest(f"question {n} asks for a code: it can't be multiSelect")
        options = q.get("options", [] if code else None)
        least = 0 if code else MIN_OPTIONS
        if not isinstance(options, list) or not least <= len(options) <= MAX_OPTIONS:
            raise BadRequest(f"question {n} must have {least} to {MAX_OPTIONS} options")
        cleaned = []
        for m, o in enumerate(options, 1):
            if not isinstance(o, dict):
                raise BadRequest(f"question {n}, option {m} must be an object")
            label = clean_text(o.get("label"), f"question {n}, option {m}'s label")
            if len(label) > 200 or "\n" in label:
                raise BadRequest(f"question {n}, option {m}'s label must be one line of at most 200 characters")
            cleaned.append({"label": label,
                            "description": clean_text(o.get("description"), "description", empty_ok=True)[:2000]})
        if len({o["label"] for o in cleaned}) != len(cleaned):
            raise BadRequest(f"question {n}'s options must have different labels")
        out.append({"question": question, "header": header, "multiSelect": multi, "options": cleaned,
                    **({"code": True} if code else {})})
    return out


def one_line(text):
    return " ".join(text.split())


def ask_text(questions):
    """An ask's plain text: what the CLI shows of it in a thread."""
    lines = ["QUESTIONS (a form on the desk):"]
    for n, q in enumerate(questions, 1):
        lines.append(f"{n}. [{q['header']}] {one_line(q['question'])}" + (" (choose any)" if q["multiSelect"] else "")
                     + (f" (a {CODE_DIGITS}-digit code)" if q.get("code") else ""))
        for o in q["options"]:
            lines.append(f"   - {o['label']}" + (f": {one_line(o['description'])}" if o["description"] else ""))
    return "\n".join(lines)


def clean_answers(raw, questions):
    """The page's answers: one per question, {"choices": [option indexes], "other": text or null}, and for a code
    question "code": exactly 6 digits or null (no Other there). One choice (an option, Other or the code) for a
    single-choice question; at least one for multiSelect."""
    if not isinstance(raw, list) or len(raw) != len(questions):
        raise BadRequest(f"answers must be a list of {len(questions)} answers, one per question")
    out = []
    for n, (a, q) in enumerate(zip(raw, questions), 1):
        if not isinstance(a, dict):
            raise BadRequest(f"answer {n} must be an object")
        choices = a.get("choices") or []
        if not isinstance(choices, list) or not all(isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(q["options"])
                                                    for i in choices) or len(set(choices)) != len(choices):
            raise BadRequest(f"answer {n}'s choices must be the indexes of its options")
        other = a.get("other")
        if other is not None and not isinstance(other, str):
            raise BadRequest(f"answer {n}'s other must be text")
        other = (other or "").strip()[:2000] or None
        code = a.get("code")
        if q.get("code"):
            if other:
                raise BadRequest(f"question {n} ({q['header']}) takes a code or an option, not other text")
            if code is not None and not (isinstance(code, str) and CODE_PATTERN.fullmatch(code)):
                raise BadRequest(f"question {n} ({q['header']})'s code must be exactly {CODE_DIGITS} digits")
        elif code is not None:
            raise BadRequest(f"question {n} ({q['header']}) doesn't ask for a code")
        picked = len(choices) + (1 if other else 0) + (1 if code else 0)
        if picked == 0:
            raise BadRequest(f"question {n} ({q['header']}) has no answer")
        if not q["multiSelect"] and picked > 1:
            raise BadRequest(f"question {n} ({q['header']}) takes one answer")
        out.append({"header": q["header"], "question": q["question"], "choices": sorted(choices),
                    "labels": [q["options"][i]["label"] for i in sorted(choices)], "other": other,
                    **({"code": code} if q.get("code") else {})})
    return out


def mask_codes(answers):
    """The answers as every view but the agent's shows them: a given code masked."""
    return [a | {"code": CODE_MASK} if a.get("code") else a for a in answers]


def answer_text(ask_id, answers):
    """An answer's plain text, one line per question: what the agent reads in its inbox."""
    lines = [f"ANSWERS to ask #{ask_id}:"]
    for n, a in enumerate(answers, 1):
        picked = a["labels"] + ([f"Other: {one_line(a['other'])}"] if a["other"] else []) \
            + ([f"Code: {a['code']}"] if a.get("code") else [])
        lines.append(f"{n}. [{a['header']}] {one_line(a['question'])} → {'; '.join(picked)}")
    return "\n".join(lines)


def seen_up_to(body):
    """The newest owner comment the agent was shown (`upTo`, a comment id); none: every comment, as before"""
    up_to = body.get("upTo")
    if up_to is None:
        return None
    if not isinstance(up_to, int) or isinstance(up_to, bool) or up_to < 0:
        raise BadRequest("upTo must be a comment id")
    return up_to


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
        "connect-src 'self'; img-src data: blob: 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    })


async def socket(request):
    ws = web.WebSocketResponse(heartbeat=HEARTBEAT_SECONDS)
    await ws.prepare(request)
    hub.sockets[ws] = request.get("person")
    log.info("socket open via %s (%d live)", request.host, len(hub.sockets))
    await hub.push_presence()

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
            await ws.send_str(json.dumps({"type": "presence", **presence.board()}, ensure_ascii=False))
            log.info("socket hello, last seen #%s, %d missed", last, len(missed))
    finally:
        pinger.cancel()
        hub.sockets.pop(ws, None)
        log.info("socket closed (%d live)", len(hub.sockets))
        await hub.push_presence()
    return ws


async def status(request):
    return json_response({"sockets": len(hub.sockets)})


async def list_tickets(request):
    return json_response(desk.all())


def who(request):
    return request["who"]


async def inbox(request):
    sender = request.query.get("from") or None
    try:
        wait = min(float(request.query.get("wait", "0")), LONG_POLL_MAX)
    except ValueError:
        raise BadRequest("wait must be a number of seconds")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(wait, 0)
    me = who(request)
    reveal = me.kind == "agent"  # a code answer in clear for the agent that asked, never for a person's view
    found = desk.inbox(sender, me, reveal)
    if found or wait <= 0:
        return json_response(found)
    presence.waiting(me, +1)  # listening: online on the board while it waits
    await hub.push_presence()
    try:
        while not found and loop.time() < deadline:
            signal = hub.comment_signal
            try:
                await asyncio.wait_for(signal.wait(), deadline - loop.time())
            except TimeoutError:
                break
            found = desk.inbox(sender, me, reveal)
    finally:
        presence.waiting(me, -1)
        # Not pushed here: the next wait follows at once, and the board's tick notices one that didn't
    return json_response(found)


async def create(request):
    who(request).need("create", "print tickets")
    ticket = desk.create(await read_json(request), who(request))
    log.info("printed #%d", ticket["id"])
    await hub.publish({"type": "new", "ticket": ticket})
    return json_response(ticket, 201)


async def open_ticket(request):
    who(request).need("create", "open tickets")
    ticket = desk.open(await read_json(request), request.get("person"))
    log.info("owner opened #%d%s", ticket["id"], f", rewrite asked of {ticket['rewriteFor']}" if ticket["rewriteFor"] else "")
    hub.comment_arrived()
    await hub.publish({"type": "new", "ticket": ticket})
    return json_response(ticket, 201)


async def senders(request):
    return json_response(desk.senders())


async def people_list(request):
    """Names, avatars and who is looking: the page draws writers with them. Never the emails."""
    renamed = desk.labels()["person"]
    listed = await asyncio.to_thread(people.public)
    for p in listed:  # the owner's name for a person (#314) is the name the page shows everywhere
        if renamed.get(p["id"]):
            p["realName"], p["name"] = p["name"], renamed[p["id"]]
            p["initials"] = "".join(w[0] for w in p["name"].split()[:2]).upper() or p["initials"]
    return json_response({"people": listed, "me": request.get("person")})


async def change(request):
    number = ticket_id(request)
    desk.need_manage(desk.get(number), who(request))
    ticket = desk.update(number, await read_json(request))
    if ticket["state"] == "trash":
        presence.drop_ticket(number)
        await hub.push_presence()
    if ticket["assignPending"] or ticket["rewriteFor"]:
        hub.comment_arrived()  # wakes the agent it was assigned to, or asked to rewrite it
    await hub.publish({"type": "update", "ticket": ticket})
    return json_response(ticket)


async def remove(request):
    number = ticket_id(request)
    desk.need_manage(desk.get(number), who(request))
    desk.delete(number)
    await hub.publish({"type": "delete", "id": number})
    return json_response({"deleted": number})


async def comment(request):
    who(request).need("reply", "comment")
    ticket = desk.comment(ticket_id(request), await read_json(request), request.get("person"))
    hub.comment_arrived()
    await hub.publish({"type": "update", "ticket": ticket})
    return json_response(ticket)


async def reply(request):
    who(request).need("reply", "reply")
    ticket = desk.reply(ticket_id(request), await read_json(request), who(request))
    if ticket["comments"] and ticket["comments"][-1]["mentions"]:
        hub.comment_arrived()  # wakes the agents it mentions
    await hub.publish({"type": "update", "ticket": ticket})
    return json_response(ticket)


async def ask(request):
    """An agent asks the owner a question set on a ticket (ticket ask)."""
    who(request).need("reply", "ask questions")
    number = ticket_id(request)
    comment_id = desk.ask(number, await read_json(request), who(request))
    ticket = desk.get(number)
    log.info("question form %d on #%d", comment_id, number)
    await hub.publish({"type": "update", "ticket": ticket})
    return json_response({"id": comment_id, "ticket": ticket}, 201)


async def answer(request):
    """A person submits a question form's answers from the page: an owner comment that wakes the agent."""
    who(request).need("reply", "answer questions")
    ticket = desk.answer(ticket_id(request), int(request.match_info["ask"]), await read_json(request), request.get("person"))
    hub.comment_arrived()
    await hub.publish({"type": "update", "ticket": ticket})
    return json_response(ticket)


async def ask_status(request):
    """Whether an ask is answered ({"ticket", "answer": comment or null}); ?wait=N waits up to N s for it."""
    try:
        wait = min(float(request.query.get("wait", "0")), LONG_POLL_MAX)
    except ValueError:
        raise BadRequest("wait must be a number of seconds")
    ask_id = int(request.match_info["ask"])
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(wait, 0)
    reveal = who(request).kind == "agent"
    number, found = desk.answer_of(ask_id, reveal)
    while found is None and loop.time() < deadline:
        signal = hub.comment_signal
        try:
            await asyncio.wait_for(signal.wait(), deadline - loop.time())
        except TimeoutError:
            break
        number, found = desk.answer_of(ask_id, reveal)
    return json_response({"ask": ask_id, "ticket": number, "answer": found})


async def rewrite(request):
    number = ticket_id(request)
    t, me = desk.get(number), who(request)
    # The agent asked to rewrite it may, whatever its role; otherwise as any change
    if not (t["rewriteFor"] and t["rewriteFor"] in {me.name, me.session}):
        desk.need_manage(t, me)
    ticket = desk.rewrite(number, await read_json(request))
    await hub.publish({"type": "update", "ticket": ticket})
    return json_response(ticket)


async def upload(request):
    """Files for a comment, a reply or a new ticket: multipart, each part a file, at most MAX_FILE each.
    Answers their ids; the comment that sends them takes them (JSON "files": [ids])."""
    who(request).need("reply", "attach files")
    reader = await request.multipart()
    stored, temps = [], []
    pending = DATA / "files" / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    try:
        while (part := await reader.next()) is not None:
            if not getattr(part, "filename", None):
                await part.release()
                continue
            if len(temps) >= MAX_FILES:
                raise BadRequest(f"at most {MAX_FILES} files at once")
            name = display_name(part.filename)
            temp = pending / f".upload-{os.getpid()}-{id(request)}-{len(temps)}"
            temps.append((temp, name))
            size, head = 0, b""
            with open(temp, "wb") as out:
                while chunk := await part.read_chunk(256 * 1024):
                    size += len(chunk)
                    if size > MAX_FILE:
                        raise BadRequest(f"{name} is over {MAX_FILE // (1024 * 1024)} MB")
                    if len(head) < 16:
                        head += chunk[:16 - len(head)]
                    out.write(chunk)
            if not size:
                raise BadRequest(f"{name} is empty")
        if not temps:
            raise BadRequest("no files in the upload")
        # All arrived whole: only now do they become uploads
        for temp, name in temps:
            with open(temp, "rb") as f:
                head = f.read(16)
            stored.append(desk.add_upload(name, sniff_type(head), temp.stat().st_size, temp))
    finally:
        for temp, _ in temps:
            temp.unlink(missing_ok=True)
    log.info("uploaded %d file(s)", len(stored))
    return json_response(stored, 201)


async def get_file(request):
    """An attachment, behind the same login. Images show in the page; everything else only downloads."""
    row = desk.file(int(request.match_info["id"]))
    image = row["type"] in IMAGE_TYPES
    disposition = "inline" if image else "attachment"
    return web.FileResponse(DATA / row["path"], headers={
        "Content-Type": row["type"] if image else "application/octet-stream",
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{urllib.parse.quote(row['name'])}",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cache-Control": "private, max-age=31536000, immutable",
    })


async def ack(request):
    who(request).need("reply", "mark comments handled")
    ticket = desk.handle(ticket_id(request), who(request), rewrite_too=True, up_to=seen_up_to(await read_json(request)))
    await hub.publish({"type": "update", "ticket": ticket})
    return json_response(ticket)


# ── Agents: joining, who am I, working on, the online board ──
async def ask_join(request):
    answer = desk.ask_join(await read_json(request))
    log.info("join request #%d", answer["id"])
    await hub.publish({"type": "members"})
    return json_response(answer, 201)


async def poll_join(request):
    body = await read_json(request)
    answer = desk.poll_join(int(request.match_info["id"]), body.get("secret"))
    if answer["status"] == "accepted":
        log.info("join request #%s: token handed out", request.match_info["id"])
        await hub.publish({"type": "members"})
    return json_response(answer)


async def whoami(request):
    me = who(request)
    extra = {"roleName": ROLE_NAMES.get(me.role), "session": me.session}
    if request.get("refusal"):
        extra["refused"] = request["refusal"]
    elif me.kind == "agent" and me.id is not None:
        row = desk.account(me.name)
        extra["account"] = row["kind"] if row else None
    return json_response(me.public() | extra)


async def working(request):
    """An agent says what it is working on ({"ticket": N, "note": "..."}), or that it stopped ({"ticket": null})."""
    body = await read_json(request)
    me = who(request)
    number = body.get("ticket")
    if number is None:
        # Idle: the ticket it was on goes back to what its chat says (unless it was marked done or needs-you)
        held = (presence._get(me)["working"] or {}).get("ticket")
        presence.idle(me)
        if held:
            try:
                t = desk.get(held)
            except NotFound:
                t = None
            if t and t["agentState"] == "working" and t["agentStateBy"] == me.session:
                await hub.publish({"type": "update", "ticket": desk.set_agent_state(held, None, None)})
    else:
        if not isinstance(number, int) or isinstance(number, bool):
            raise BadRequest("ticket must be a ticket number")
        desk.get(number)
        note = clean_text(body.get("note"), "note", empty_ok=True)[:120]
        presence.work(me, number, note)
        await hub.publish({"type": "update", "ticket": desk.set_agent_state(number, "working", me.session)})
    await hub.push_presence()
    return json_response(presence.board())


async def agent_state(request):
    """An agent says where a ticket stands: {"ticket": N, "state": "working" | "needs-you" | "done", "note": "..."}.
    working also shows the working sign; needs-you and done clear it."""
    body = await read_json(request)
    me = who(request)
    me.need("reply", "set a ticket's state")
    number, state = body.get("ticket"), body.get("state")
    if not isinstance(number, int) or isinstance(number, bool):
        raise BadRequest("ticket must be a ticket number")
    if state not in AGENT_STATES:
        raise BadRequest("state must be working, needs-you or done")
    note = clean_text(body.get("note"), "note", empty_ok=True)[:120]
    ticket = desk.set_agent_state(number, AGENT_STATES[state], me.session)
    if state == "working":
        presence.work(me, number, note)
    else:
        presence.drop_ticket(number)
    await hub.publish({"type": "update", "ticket": ticket})
    await hub.push_presence()
    return json_response(ticket)


async def online(request):
    board = presence.board()
    labels = desk.labels()
    names = {p["id"]: labels["person"].get(p["id"]) or p["name"] for p in people.load()}
    return json_response(board | {"names": names, "labels": labels})


def need_owner(request):
    if not who(request).owner:
        raise Forbidden("only the owner can manage who is on the desk")


async def get_reads(request):
    return json_response(desk.reads(request.get("person")))


async def post_reads(request):
    """A device read something: kept for the person, and every other page of theirs marks it read too."""
    body = await read_json(request)
    seen = desk.mark_reads(request.get("person"), body.get("seen"))
    if seen:
        await hub.publish_to(request.get("person"), {"type": "read", "seen": seen})
    return json_response({"seen": seen})


async def get_notifications(request):
    return json_response(desk.notifications(request.get("person")))


async def post_notifications(request):
    """Mentions read: kept for the person; their other pages take it at once."""
    person = request.get("person")
    marked = desk.mark_notifications(person, await read_json(request))
    if marked:
        await hub.publish_to(person, {"type": "notifications"})
    return json_response({"marked": marked, "unread": desk.notifications(person)["unread"]})


async def members(request):
    """People and agents with their roles; the owner also sees the join requests waiting."""
    me = who(request)
    labels = desk.labels()
    body = {"roles": ROLE_NAMES, "me": me.public(),
            "people": [{"id": p["id"], "name": labels["person"].get(p["id"]) or p["name"], "realName": p["name"],
                        "owner": bool(p.get("owner")), "role": desk.person_role(p)} for p in people.load()],
            "agents": [a for a in desk.agents() if not a["revoked"] or me.owner],
            "labels": labels}
    if me.owner:
        body["joins"] = desk.joins()
    return json_response(body)


async def answer_join(request):
    need_owner(request)
    agent = desk.answer_join(int(request.match_info["id"]), await read_json(request))
    if agent:
        desk.rekey_presence()
        presence.load()
        await hub.push_presence()
    await hub.publish({"type": "members"})
    return json_response({"agent": agent})


async def remove_agent(request):
    need_owner(request)
    name = desk.remove_agent(int(request.match_info["id"]))
    presence.load()
    log.info("account removed")
    await hub.publish({"type": "members"})
    await hub.push_presence()
    return json_response({"removed": name})


async def add_agent(request):
    need_owner(request)
    answer = desk.add_agent(await read_json(request))
    await hub.publish({"type": "members"})
    return json_response(answer, 201)


async def change_agent(request):
    need_owner(request)
    agent = desk.change_agent(int(request.match_info["id"]), await read_json(request))
    await hub.publish({"type": "members"})
    return json_response(agent)


async def set_label(request):
    """The owner names a PC, a session or agent, or a person (#313, #314); an empty label goes back to the real name."""
    need_owner(request)
    answer = desk.set_label(await read_json(request))
    await hub.publish({"type": "members"})
    return json_response(answer)


async def change_person(request):
    need_owner(request)
    answer = desk.set_person_role(request.match_info["id"], await read_json(request))
    await hub.publish({"type": "members"})
    return json_response(answer)


async def presence_tick(app):
    """Every 15 s: the board again if someone went quiet or offline."""
    async def tick():
        while True:
            await asyncio.sleep(15)
            try:
                await hub.push_presence()
            except Exception:  # never let the board stop the desk
                log.exception("presence tick failed")
    task = asyncio.create_task(tick())
    yield
    task.cancel()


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
    app.cleanup_ctx.append(presence_tick)
    a = AGENT_PREFIX
    # The agents' API: the same desk, token login (or this PC), everything an agent does under one path
    app.add_routes([
        web.post(a + "join", ask_join),
        web.post(a + r"join/{id:\d+}", poll_join),
        web.get(a + "whoami", whoami),
        web.get(a + "tickets", list_tickets),
        web.post(a + "tickets", create),
        web.get(a + "inbox", inbox),
        web.patch(a + r"tickets/{id:\d+}", change),
        web.post(a + r"tickets/{id:\d+}/reply", reply),
        web.post(a + r"tickets/{id:\d+}/rewrite", rewrite),
        web.post(a + r"tickets/{id:\d+}/ack", ack),
        web.post(a + r"tickets/{id:\d+}/ask", ask),
        web.get(a + r"asks/{ask:\d+}", ask_status),
        web.post(a + "uploads", upload),
        web.get(a + r"files/{id:\d+}", get_file),
        web.post(a + "working", working),
        web.post(a + "state", agent_state),
        web.get(a + "online", online),
        web.get(a + "members", members),
    ])
    app.add_routes([
        web.get("/api/members", members),
        web.get("/api/reads", get_reads),
        web.post("/api/reads", post_reads),
        web.get("/api/notifications", get_notifications),
        web.post("/api/notifications/read", post_notifications),
        web.post("/api/members/agents", add_agent),
        web.patch(r"/api/members/agents/{id:\d+}", change_agent),
        web.delete(r"/api/members/agents/{id:\d+}", remove_agent),
        web.patch(r"/api/members/people/{id}", change_person),
        web.patch("/api/members/labels", set_label),
        web.post(r"/api/members/joins/{id:\d+}", answer_join),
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
        web.post(r"/api/tickets/{id:\d+}/rewrite", rewrite),
        web.post(r"/api/tickets/{id:\d+}/ack", ack),
        web.post(r"/api/tickets/{id:\d+}/asks/{ask:\d+}/answer", answer),
        web.post("/api/uploads", upload),
        web.get(r"/api/files/{id:\d+}", get_file),
    ])
    return app


def main():
    global desk, page, version
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    page = (ROOT / "index.html").read_bytes()
    scripts = ("marked.min.js", "purify.min.js", "highlight.min.js")
    styles = ("hljs-light.min.css", "hljs-dark.min.css")
    version = hashlib.sha256(page + b"".join((ROOT / "vendor" / n).read_bytes() for n in scripts + styles)).hexdigest()[:12]
    page = page.replace(b"__PAGE_VERSION__", version.encode(), 1)
    # Markdown in tickets: marked and DOMPurify; code colours: highlight.js (11.11.1) with GitHub's light and dark
    # styles, each for its colour scheme (#148). All pinned in vendor/ and inlined, so the page needs no other source
    vendor = b"".join(b"<script>" + (ROOT / "vendor" / name).read_bytes().replace(b"</script", b"<\\/script") + b"</script>"
                      for name in scripts)
    light, dark = ((ROOT / "vendor" / name).read_bytes().replace(b"</style", b"<\\/style") for name in styles)
    vendor += (b"<style>@media (prefers-color-scheme: light) {" + light + b"}"
               b"@media (prefers-color-scheme: dark) {" + dark + b"}</style>")
    page = page.replace(b"<!--VENDOR-->", vendor, 1)
    desk = Desk(DATA / "desk.sqlite3")
    desk.sweep_pending()
    desk.rekey_presence()
    presence.load()
    log.info("Ticket Desk on http://%s:%d", HOST, PORT)
    web.run_app(make_app(), host=HOST, port=PORT, access_log=None, print=None, shutdown_timeout=1)


if __name__ == "__main__":
    main()
