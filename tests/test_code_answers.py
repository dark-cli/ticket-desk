#!/usr/bin/env python3
"""Code questions ("code": true): validation and masking, on a throwaway desk in a temporary folder (no server).

    python3 tests/test_code_answers.py

A code answer is exactly 6 digits; every view of it (the page, the thread's text, the board) shows it masked,
and only the agent's inbox and ask poll (reveal) carry it in clear."""
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ["TICKET_DESK_DATA"] = tempfile.mkdtemp(prefix="desk-code-")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402

failures = []
CODE = "042917"
MASK = server.CODE_MASK


def check(what, condition, detail=""):
    print(("ok    " if condition else "FAIL  ") + what + (f"  ({detail})" if detail and not condition else ""))
    if not condition:
        failures.append(what)


def refused(what, fn):
    try:
        fn()
    except server.BadRequest as e:
        check(what, True)
        return str(e)
    check(what, False, "accepted")
    return ""


DEPLOY = {"question": "Type the 6-digit code from your authenticator app to deploy to production.",
          "header": "Deploy code", "multiSelect": False, "code": True,
          "options": [{"label": "Not now", "description": "Don't deploy yet"}]}
PLAIN = {"question": "Which way?", "header": "Approach", "multiSelect": False,
         "options": [{"label": "A", "description": ""}, {"label": "B", "description": ""}]}

# 1. Questions: a code question may have 0 to 4 options; others still need 2 to 4
only = server.clean_questions([{"question": "Code?", "header": "Code", "code": True}])
check("a code question with no options is accepted", only[0]["code"] is True and only[0]["options"] == [])
check("a code question with one option is accepted", len(server.clean_questions([DEPLOY])[0]["options"]) == 1)
check("a plain question keeps its shape (no code key)", "code" not in server.clean_questions([PLAIN])[0])
refused("a plain question with one option is refused", lambda: server.clean_questions([PLAIN | {"options": PLAIN["options"][:1]}]))
refused("a code question can't be multiSelect", lambda: server.clean_questions([DEPLOY | {"multiSelect": True}]))
refused("code must be true or false", lambda: server.clean_questions([DEPLOY | {"code": "yes"}]))
refused("a code question with 5 options is refused",
        lambda: server.clean_questions([DEPLOY | {"options": [{"label": str(i)} for i in range(5)]}]))
check("the ask's text says it asks for a code", "6-digit code" in server.ask_text(server.clean_questions([DEPLOY])))

# 2. Answers: exactly 6 ASCII digits, or an option; never other text
qs = server.clean_questions([DEPLOY, PLAIN])
good = server.clean_answers([{"code": CODE}, {"choices": [0]}], qs)
check("6 digits are accepted and returned as code", good[0]["code"] == CODE and good[0]["choices"] == [])
check("a plain answer gets no code key", "code" not in good[1])
check("an option instead of a code is accepted",
      server.clean_answers([{"choices": [0]}, {"choices": [1]}], qs)[0] == {
          "header": "Deploy code", "question": DEPLOY["question"], "choices": [0], "labels": ["Not now"],
          "other": None, "code": None})
for bad in ("12345", "1234567", "12345a", "١٢٣٤٥٦", " 123456", "12 345", 123456, True):
    refused(f"code {bad!r} is refused", lambda bad=bad: server.clean_answers([{"code": bad}, {"choices": [0]}], qs))
refused("a code and an option together are refused", lambda: server.clean_answers([{"code": CODE, "choices": [0]}, {"choices": [0]}], qs))
refused("other text on a code question is refused", lambda: server.clean_answers([{"other": CODE}, {"choices": [0]}], qs))
refused("no answer on a code question is refused", lambda: server.clean_answers([{}, {"choices": [0]}], qs))
refused("a code on a plain question is refused", lambda: server.clean_answers([{"code": CODE}, {"code": CODE}], qs))

# 3. On a desk: stored and shown masked, in clear only for the agent's reads
desk = server.Desk(Path(os.environ["TICKET_DESK_DATA"]) / "desk.sqlite3")
number = desk.create({"kind": "ASK", "title": "Deploy?", "lines": ["The release is ready."]})["id"]
check("a test ticket was printed", number is not None)
ask_id = desk.ask(number, {"questions": [DEPLOY]})
desk.answer(number, ask_id, {"answers": [{"code": CODE}]})

raw = desk.db.execute("SELECT text, data FROM comments WHERE ask_id = ?", (ask_id,)).fetchone()
check("the stored text is masked", CODE not in raw["text"] and MASK in raw["text"], raw["text"])
check("the stored data keeps the code for the agent", json.loads(raw["data"])["answers"][0]["code"] == CODE)

everyone = json.dumps([desk.get(number), desk.all(), desk.answer_of(ask_id), desk.inbox()], ensure_ascii=False)
check("the page's views never carry the code", CODE not in everyone)
shown = next(c for c in desk.get(number)["comments"] if c.get("kind") == "answer")
check("the page shows the code masked", shown["data"]["answers"][0]["code"] == MASK and f"Code: {MASK}" in shown["text"])

_, mine = desk.answer_of(ask_id, reveal=True)
check("the agent's ask poll carries the code", mine["data"]["answers"][0]["code"] == CODE and f"Code: {CODE}" in mine["text"])
inbox = desk.inbox(reveal=True)
answer = next(c for t in inbox for c in t["comments"] if c.get("kind") == "answer")
check("the agent's inbox carries the code", f"Code: {CODE}" in answer["text"] and answer["data"]["answers"][0]["code"] == CODE)

# An option instead of a code: nothing to mask
ask2 = desk.ask(number, {"questions": [DEPLOY]})
desk.answer(number, ask2, {"answers": [{"choices": [0]}]})
_, later = desk.answer_of(ask2)
check("an option answer reads as its label", "Not now" in later["text"] and later["data"]["answers"][0]["code"] is None)

print(f"\n{'FAILED: ' + ', '.join(failures) if failures else 'all passed'}")
sys.exit(1 if failures else 0)
