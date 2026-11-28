#!/usr/bin/env python3
"""Which PC and which session (#313) and the owner's names (#314), on a throwaway desk (no running server).

    python3 tests/test_places.py

Clients send their PC's hostname (X-Desk-Host) and, for an agent acting under its own name, the session that runs
it (X-Ticket-Session). The online board shows both per session; an account keeps the PC it was last heard from;
an older client that sends neither still works and keeps what was known. The owner names a PC, a session or a
person (PATCH /api/members/labels); the board, the members list and the people list carry the names."""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

DATA = Path(tempfile.mkdtemp(prefix="desk-places-"))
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


server.desk = server.Desk(DATA / "desk.sqlite3")
server.presence.load()


def session(board, name):
    return next((a for a in board["agents"] if a["session"] == name), None)


async def main():
    client = TestClient(TestServer(server.make_app()))
    await client.start_server()
    server.LOCAL_HOSTS.add(f"127.0.0.1:{client.port}")  # this PC, on the test server's port
    try:
        # 1. A session on its PC; an agent it runs, on the same PC
        await client.get("/api/agent/whoami", headers={"X-Ticket-From": "zz-main", "X-Desk-Host": "max-pc"})
        await client.get("/api/agent/whoami", headers={"X-Ticket-From": "zz-worker", "X-Desk-Host": "max-pc",
                                                        "X-Ticket-Session": "zz-main"})
        board = await (await client.get("/api/agent/online")).json()
        main_s, worker = session(board, "zz-main"), session(board, "zz-worker")
        check("the session shows its PC", main_s and main_s["host"] == "max-pc", main_s)
        check("a session runs itself: no parent", main_s and main_s["parent"] is None, main_s)
        check("the agent shows its PC and the session that runs it",
              worker and worker["host"] == "max-pc" and worker["parent"] == "zz-main", worker)

        # 2. An older client sends neither: it still works, and what was known stays
        r = await client.get("/api/agent/whoami", headers={"X-Ticket-From": "zz-worker"})
        check("an older client still works", r.status == 200, r.status)
        worker = session(await (await client.get("/api/agent/online")).json(), "zz-worker")
        check("its PC and session stay as last told", worker["host"] == "max-pc" and worker["parent"] == "zz-main", worker)
        await client.get("/api/agent/whoami", headers={"X-Ticket-From": "zz-old"})
        old = session(await (await client.get("/api/agent/online")).json(), "zz-old")
        check("a session never told its PC shows none", old and old["host"] is None and old["parent"] is None, old)

        # 3. Kept across a restart (the presence table)
        server.presence.load()
        worker = session(server.presence.board(), "zz-worker")
        check("PC and session are kept in the database", worker["host"] == "max-pc" and worker["parent"] == "zz-main", worker)

        # 4. An account (a session with its own token) keeps the PC it was last heard from
        added = server.desk.add_agent({"name": "zz-remote", "role": "own"})
        r = await client.get("/api/agent/whoami", headers={"Authorization": f"Bearer {added['token']}",
                                                            "X-Ticket-From": "zz-remote", "X-Desk-Host": "joy1"})
        check("a token call with a PC works", r.status == 200, r.status)
        accounts = {a["name"]: a for a in (await (await client.get("/api/members")).json())["agents"]}
        check("the account keeps its PC", accounts["zz-remote"]["host"] == "joy1", accounts.get("zz-remote"))
        remote = session(await (await client.get("/api/agent/online")).json(), "zz-remote")
        check("its session shows the PC", remote and remote["host"] == "joy1", remote)

        # 5. A header that isn't a plain name is ignored
        await client.get("/api/agent/whoami", headers={"X-Ticket-From": "zz-odd", "X-Desk-Host": "x" * 200})
        odd = session(await (await client.get("/api/agent/online")).json(), "zz-odd")
        check("a long PC name is cut to 60", odd and odd["host"] == "x" * 60, odd)

        # 6. The owner's names: a PC, a session, a person
        for body in ({"kind": "host", "key": "joy1", "label": "Zuher's PC"},
                     {"kind": "session", "key": "this PC", "label": "Desk watcher"},
                     {"kind": "person", "key": "zuher", "label": "Zuher"}):
            r = await client.patch("/api/members/labels", json=body)
            check(f"naming a {body['kind']} is saved", r.status == 200, await r.text())
        members = await (await client.get("/api/members")).json()
        check("the members list carries the names", members["labels"] == {
            "host": {"joy1": "Zuher's PC"}, "session": {"this PC": "Desk watcher"}, "person": {"zuher": "Zuher"}},
            members["labels"])
        zuher = next(p for p in members["people"] if p["id"] == "zuher")
        check("a renamed person: the new name and the real one", zuher["name"] == "Zuher" and zuher["realName"] == "Zuher Test", zuher)
        listed = {p["id"]: p for p in (await (await client.get("/api/people")).json())["people"]}
        check("the people list shows the new name", listed["zuher"]["name"] == "Zuher" and listed["ali"]["name"] == "Ali Test")
        online = await (await client.get("/api/agent/online")).json()
        check("the online board's names too", online["names"]["zuher"] == "Zuher" and online["labels"]["host"]["joy1"] == "Zuher's PC")

        # 7. An empty name goes back to the real one; bad names are refused
        r = await client.patch("/api/members/labels", json={"kind": "host", "key": "joy1", "label": ""})
        check("an empty name clears it", r.status == 200 and "joy1" not in server.desk.labels()["host"])
        for body, why in (({"kind": "ticket", "key": "a", "label": "b"}, "an unknown kind"),
                          ({"kind": "person", "key": "nobody", "label": "b"}, "an unknown person"),
                          ({"kind": "host", "key": "a", "label": "b" * 61}, "a name over 60")):
            r = await client.patch("/api/members/labels", json=body)
            check(f"{why} is refused", r.status in (400, 404), r.status)
        r = await client.patch("/api/members/labels", headers={"Authorization": f"Bearer {added['token']}"},
                               json={"kind": "host", "key": "joy1", "label": "x"})
        check("an agent's token can't name anything", r.status == 403, r.status)
    finally:
        await client.close()


asyncio.run(main())
print(f"\n{len(failures)} failed" if failures else "\nall passed")
sys.exit(1 if failures else 0)
