#!/usr/bin/env python3
"""Notifications (#273): a person's mentions as a list with read marks, on a throwaway desk (no running server).

    python3 tests/test_notifications.py

Two people (an owner and a teammate) and an agent mention each other; each sees only the mentions of them by
others, newest first, with who, the ticket, an excerpt and the time; read marks are per person and kept on the
desk. The page's API (GET /api/notifications, POST /api/notifications/read) is checked through aiohttp's test
client, as this PC (the owner)."""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

DATA = Path(tempfile.mkdtemp(prefix="desk-notifications-"))
os.environ["TICKET_DESK_DATA"] = str(DATA)
(DATA / "people.json").write_text(json.dumps({"people": [
    {"id": "ali", "name": "Ali Test", "owner": True, "emails": ["ali@example.com"]},
    {"id": "zuher", "name": "Zuher Test", "owner": True, "emails": ["zuher@example.com"]},
]}))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

failures = []


def check(what, condition, detail=""):
    print(("ok    " if condition else "FAIL  ") + what + (f"  ({detail})" if detail and not condition else ""))
    if not condition:
        failures.append(what)


desk = server.desk = server.Desk(DATA / "desk.sqlite3")
agent = server.Who("agent", None, "zz-agent", "all", session="zz-agent")

# 1. Mentions of a person by others become their notifications, newest first
first = desk.create({"kind": "FYI", "title": "First ticket", "lines": ["one"]})["id"]
second = desk.create({"kind": "FYI", "title": "Second ticket", "lines": ["two"]})["id"]
desk.comment(first, {"text": "@zuher please look", "mentions": ["person:zuher"]}, person="ali")
long_text = "Words before. " * 30 + "@zuher the part that matters is here. " + "Words after. " * 30
desk.reply(second, {"text": long_text, "mentions": ["zuher"]}, agent)
desk.comment(second, {"text": "@zuher a note to myself", "mentions": ["person:zuher"]}, person="zuher")
desk.comment(second, {"text": "@ali thanks", "mentions": ["person:ali"]}, person="zuher")

z = desk.notifications("zuher")
check("Zuher has two notifications, not his own @ of himself", len(z["items"]) == 2, z)
check("two unread", z["unread"] == 2, z["unread"])
newest, oldest = z["items"]
check("newest first: the agent's reply on the second ticket", newest["ticketId"] == second and oldest["ticketId"] == first)
check("who: the agent by its name", newest["by"] == {"kind": "agent", "name": "zz-agent"}, newest["by"])
check("who: a person by id and name", oldest["by"] == {"kind": "person", "id": "ali", "name": "Ali Test"}, oldest["by"])
check("the ticket's title", oldest["title"] == "First ticket" and newest["title"] == "Second ticket")
check("a short excerpt", oldest["excerpt"] == "@zuher please look", oldest["excerpt"])
check("a long one is cut around the mention", "@zuher the part" in newest["excerpt"] and len(newest["excerpt"]) <= 142
      and newest["excerpt"].startswith("…") and newest["excerpt"].endswith("…"), newest["excerpt"])
check("each has its time and is unread", all(i["createdAt"] and not i["read"] for i in z["items"]))

a = desk.notifications("ali")
check("Ali has only his own: one", len(a["items"]) == 1 and a["items"][0]["by"]["id"] == "zuher", a)
check("no person: nothing", desk.notifications(None) == {"items": [], "unread": 0})

# 2. Read marks: per person, only one's own, kept on the desk
marked = desk.mark_notifications("ali", {"ids": [oldest["id"]]})
check("Ali can't mark Zuher's notification", marked == [] and desk.notifications("zuher")["unread"] == 2)
marked = desk.mark_notifications("zuher", {"ids": [oldest["id"]]})
check("Zuher marks one read", marked == [oldest["id"]] and desk.notifications("zuher")["unread"] == 1)
check("it stays in the list, read", next(i for i in desk.notifications("zuher")["items"] if i["id"] == oldest["id"])["read"])
check("marking it again changes nothing", desk.mark_notifications("zuher", {"ids": [oldest["id"]]}) == [])
check("Ali's stays unread", desk.notifications("ali")["unread"] == 1)
check("Mark all read", desk.mark_notifications("zuher", {"all": True}) == [newest["id"]] and desk.notifications("zuher")["unread"] == 0)
for bad in ({"ids": "1"}, {"ids": [True]}, {"ids": ["1"]}, {}, {"all": "yes"}):
    try:
        desk.mark_notifications("zuher", bad)
        check(f"{bad} is refused", False, "accepted")
    except server.BadRequest:
        check(f"{bad} is refused", True)
again = server.Desk(DATA / "desk.sqlite3")
check("read marks are kept on the desk", again.notifications("zuher")["unread"] == 0 and again.notifications("ali")["unread"] == 1)

# 3. A trashed ticket's mention still shows, marked trashed (the page opens the trash)
desk.update(first, {"state": "trash"})
check("trashed is said", next(i for i in desk.notifications("zuher")["items"] if i["ticketId"] == first)["trashed"])


# 4. The page's API, as this PC (the owner, Ali)
async def api():
    client = TestClient(TestServer(server.make_app()))
    await client.start_server()
    server.LOCAL_HOSTS.add(f"127.0.0.1:{client.port}")  # this PC, on the test server's port
    try:
        r = await client.get("/api/notifications")
        body = await r.json()
        check("GET /api/notifications answers the owner's", r.status == 200 and body["unread"] == 1 and len(body["items"]) == 1, body)
        r = await client.post("/api/notifications/read", json={"ids": [body["items"][0]["id"]]})
        done = await r.json()
        check("POST /api/notifications/read marks it", r.status == 200 and done == {"marked": [body["items"][0]["id"]], "unread": 0}, done)
        r = await client.post("/api/notifications/read", json={"ids": "x"})
        check("a bad body is a 400", r.status == 400, r.status)
        r = await client.post("/api/notifications/read", json={"all": True})
        check("Mark all read with nothing left", (await r.json()) == {"marked": [], "unread": 0})
    finally:
        await client.close()

asyncio.run(api())

print(f"\n{len(failures)} failed" if failures else "\nall passed")
sys.exit(1 if failures else 0)
