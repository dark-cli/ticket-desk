#!/usr/bin/env python3
"""Session accounts, ownership and mentions, end to end against a running desk (default: this PC's).

    python3 tests/test_sessions.py [URL]

Uses the ticket command as the agents do and the owner's API as the page does (from this PC it is the owner).
Its session files go to a temporary folder; its test tickets end in the trash and its test accounts are removed."""
import json
import os
import secrets
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

URL = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:4747").rstrip("/")
CLI = Path(__file__).resolve().parent.parent / "bin" / "ticket"
TMP = tempfile.mkdtemp(prefix="desk-sessions-")
ENV = os.environ | {"TICKET_DESK_URL": URL, "TICKET_DESK_SESSIONS": TMP, "TICKET_DESK_CONFIG": f"{TMP}/none.json"}
ENV.pop("TICKET_DESK_TOKEN", None)
ENV.pop("TICKET_FROM", None)
TAG = secrets.token_hex(3)
A, B, C, D = (f"zz-{n}-{TAG}" for n in ("alpha", "beta", "gamma", "denied"))
tickets, failures = [], []


def ticket(*args, ok=True):
    done = subprocess.run([sys.executable, str(CLI), *args], capture_output=True, text=True, env=ENV, timeout=60)
    out = (done.stdout + done.stderr).strip()
    if ok and done.returncode != 0:
        raise AssertionError(f"ticket {' '.join(args)} failed: {out}")
    return done.returncode, out


def owner(method, path, body=None):
    """The page's API, as the owner (this PC)."""
    request = urllib.request.Request(URL + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=15) as r:
        return json.load(r)


def check(what, condition, detail=""):
    print(("ok    " if condition else "FAIL  ") + what + (f"  ({detail})" if detail and not condition else ""))
    if not condition:
        failures.append(what)


def join_request(name):
    return next((j for j in owner("GET", "/api/members")["joins"] if j["name"] == name), None)


def peek(name):
    return ticket("inbox", "--peek", "--from", name)[1]


try:
    # 1. A session asks; it shows pending; until allowed its prints are refused
    for name in (A, B, C):
        ticket("join-session", "--name", name, "--note", "test", "--no-wait")
    j = join_request(A)
    check("the request shows pending for the owner", j is not None and j["kind"] == "session")
    code, out = ticket("print", "FYI", "should be refused", "--from", A, ok=False)
    check("a pending session's print is refused", code != 0 and f"waiting for the owner to allow {A}" in out, out)
    code, out = ticket("reply", "1", "x", "--from", A, ok=False)
    check("a pending session's reply is refused", code != 0 and "waiting for the owner" in out, out)

    # 2. The owner allows them (as the Agents panel's Allow does); the session collects its token by itself
    for name in (A, B, C):
        owner("POST", f"/api/members/joins/{join_request(name)['id']}", {"accept": True})
    accounts = {a["name"]: a for a in owner("GET", "/api/members")["agents"]}
    check("allowed sessions are accounts", all(n in accounts and accounts[n]["kind"] == "session" for n in (A, B, C)))
    out = ticket("whoami", "--from", A)[1]
    check("the session acts with its own token", "session account" in out and "its session token" in out, out)
    check("the token is kept per session, mode 600", (Path(TMP) / f"{A}.json").stat().st_mode & 0o777 == 0o600)

    # 3. It prints as itself: the ticket is its own
    number = int(ticket("print", "FYI", f"Session test {TAG}", "printed by a test session", "--from", A)[1].split()[0])
    tickets.append(number)
    t = next(x for x in owner("GET", "/api/tickets") if x["id"] == number)
    check("the ticket belongs to the session's account", t["from"] == A and t["agentName"] == A)

    # 4. The owner comments mentioning A and B: both inboxes get it, C's does not
    owner("POST", f"/api/tickets/{number}/comments", {"text": f"@{A} and @{B}: a test", "mentions": [f"agent:{A}", f"agent:{B}"]})
    check("A's inbox has it (its own, mentioned)", f"#{number}" in peek(A))
    check("B's inbox has it (mentioned)", f"#{number}" in peek(B))
    check("C's inbox does not", f"#{number}" not in peek(C))
    out = ticket("inbox", "--from", B)[1]
    check("B is told it was mentioned", f"MENTIONED YOU ON TICKET #{number}" in out, out[:200])

    # 5. B answers and mentions C; A's comment still waits for A
    ticket("reply", str(number), f"seen; @{C} over to you", "--from", B, "--mention", C)
    check("B's inbox is clear after its reply", f"#{number}" not in peek(B))
    check("A's inbox still has the owner's comment", f"#{number}" in peek(A))
    check("C's inbox now has B's mention", f"#{number}" in peek(C))
    ticket("inbox", "--from", A)
    ticket("ack", str(number), "--from", A)
    ticket("inbox", "--from", C)
    ticket("ack", str(number), "--from", C)
    check("acks clear A's and C's inboxes", f"#{number}" not in peek(A) and f"#{number}" not in peek(C))
    t = next(x for x in owner("GET", "/api/tickets") if x["id"] == number)
    check("mentions show on the ticket", {m["name"] for m in t["mentions"]} == {A, B, C})

    # 6. Deny: refused
    ticket("join-session", "--name", D, "--no-wait")
    owner("POST", f"/api/members/joins/{join_request(D)['id']}", {"accept": False})
    code, out = ticket("print", "FYI", "should be refused", "--from", D, ok=False)
    check("a denied session is refused", code != 0 and f"the owner did not allow {D}" in out, out)

    # 7. A name from before accounts still works, and the owner's watcher still reads its inbox
    number = int(ticket("print", "FYI", f"clinic-main still prints {TAG}", "--from", "clinic-main")[1].split()[0])
    tickets.append(number)
    code, _ = ticket("inbox", "--peek", "--from", "clinic-main", ok=False)
    check("clinic-main prints and peeks as before", code == 0)
finally:
    for number in tickets:
        try:
            owner("PATCH", f"/api/tickets/{number}", {"state": "trash"})
        except OSError:
            pass
    for a in owner("GET", "/api/members")["agents"]:
        if a["name"] in (A, B, C, D):
            owner("DELETE", f"/api/members/agents/{a['id']}")
    print(f"cleaned: {len(tickets)} test ticket(s) to the trash, test accounts removed")

print(f"\n{'ALL PASSED' if not failures else str(len(failures)) + ' FAILED'}")
sys.exit(1 if failures else 0)
