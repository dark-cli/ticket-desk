#!/usr/bin/env python3
"""The Ticket Desk as MCP tools (stdio), so a Claude Code session always has the desk's workflow in its tool list,
even after its context is compacted. Writes go through bin/ticket (the same checks, the same seen-comments file);
reads use the same agents' API with the CLI's own settings (the token, if any, is never shown).

Register (user scope): see README.md, "MCP server"."""
import functools
import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import sys
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "bin" / "ticket"
# The managing session's --from name, unless a tool is given another
DEFAULT_FROM = os.environ.get("TICKET_FROM") or "clinic-main"
STALE_MINUTES = 30  # a working sign whose agent has not been heard from for this long is flagged


def _load_cli():
    """bin/ticket as a module (only its settings and HTTP helpers are used; main() does not run)."""
    loader = importlib.machinery.SourceFileLoader("ticket_cli", str(CLI))
    spec = importlib.util.spec_from_loader("ticket_cli", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


cli = _load_cli()

INSTRUCTIONS = """The owner's Ticket Desk (http://127.0.0.1:4747, desk.kaleem.dev): how you report to him. Rules:
1. One TRACK ticket per running task, assigned to its agent: task_start when you spawn an agent (or start a task
   yourself), task_progress as parts finish (✅ live · 🔄 being built · ⬜ not started).
2. Mark it done the moment it is finished: task_finish(outcome="done"), or "needs-you" when he must act. Never leave
   a ticket "working" after its agent stopped; board() flags those and finished trackers not marked done.
3. Replies to the owner go ON the ticket with reply() (Markdown, short; a small table for status), never only in
   the terminal. Every inbox() item ends with reply() or ack(); a REWRITE REQUESTED item with rewrite() first.
4. Questions for him: ask() (a form on the ticket), the recommended option first. He is often away from the PC.
5. Never put passwords, tokens, secrets or patient data on a ticket, reply or attachment.
6. The desk watcher keeps running: after every wake, start ~/.cache/bear-tools/desk-wait.sh again in the background.
7. Only your own tickets: the owner talks to each session on its own tickets. Never reply, ack or act on a ticket
   another session printed (inbox() shows only yours by default: printed by you, assigned to you, or mentioning you).
8. Your own account: a new session calls join(name, note) once; the owner allows it on the desk, and every tool then
   acts as that name. Until he does, the desk refuses with "waiting for the owner to allow NAME".
Start of a session or after compaction: call board() and inbox() to see what is running, unfinished and unanswered.
If a tool says the desk is down: docker start ticket-desk."""

mcp = FastMCP("ticket-desk", instructions=INSTRUCTIONS)


# ── Helpers ──

class DeskError(Exception):
    pass


def run(args, sender=None, stdin=None):
    """One bin/ticket command; its output (stdout and stderr) as text. Raises DeskError on a failure."""
    env = os.environ | {"TICKET_FROM": sender or DEFAULT_FROM, "TICKET_SESSION": DEFAULT_FROM}
    done = subprocess.run([sys.executable, str(CLI), *args], input=stdin, capture_output=True, text=True, env=env,
                          timeout=120)
    out = (done.stdout + done.stderr).strip()
    if done.returncode != 0:
        raise DeskError(out or f"ticket {args[0]} failed ({done.returncode})")
    return out


def api(method, path, body=None, sender=None):
    """One request to the agents' API with the CLI's settings, as JSON. Raises DeskError."""
    data = None if body is None else json.dumps(body).encode()
    name = sender or DEFAULT_FROM
    headers = {"User-Agent": "ticket-desk-mcp", "X-Ticket-From": name}
    if cli.HOST:  # this PC's name, and the session running an agent: the Agents panel shows both (#313)
        headers["X-Desk-Host"] = cli.HOST
    if name != DEFAULT_FROM:
        headers["X-Ticket-Session"] = DEFAULT_FROM
    cli.collect_session(name)  # a join the owner has just allowed: its token is picked up here
    token = cli.current_token(name)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = cli.urllib.request.Request(cli.API + path, data=data, method=method, headers=headers)
    try:
        with cli.OPENER.open(request, timeout=15) as response:
            return json.load(response)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("error", str(e))
        except ValueError:
            detail = str(e)
        raise DeskError(cli.explain(e.code, detail)) from None
    except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
        raise DeskError(f"the Ticket Desk isn't responding at {cli.BASE} ({getattr(e, 'reason', e)})."
                        + (" Start it with: docker start ticket-desk" if cli.IS_LOCAL else "")) from None


def get_ticket(number):
    for t in api("GET", "/tickets"):
        if t["id"] == number:
            return t
    raise DeskError(f"no ticket #{number} (deleted or never printed)")


def guarded(fn):
    """A tool's DeskError becomes its answer (the session reads why), not a crash."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except DeskError as e:
            return f"ERROR: {e}"
        except subprocess.TimeoutExpired:
            return "ERROR: the ticket command timed out (is the desk up? docker start ticket-desk)"
    return wrapper


MARKS = {"done": "✅", "doing": "🔄", "todo": "⬜"}


def progress(lines):
    text = "\n".join(lines)
    return {k: text.count(m) for k, m in MARKS.items()}


def all_ticked(lines):
    p = progress(lines)
    return p["done"] > 0 and p["doing"] == 0 and p["todo"] == 0


def assignee_agent(ticket):
    a = ticket.get("assignee") or {}
    return a.get("name") if a.get("kind") == "agent" else None


def clear_assign_pending(ticket, sender):
    """Assigning to an agent puts the ticket in that agent's inbox (and wakes the desk watcher) until an ack.
    The managing session made the assignment itself, so it is cleared at once: only assign_pending, no comment."""
    if ticket.get("assignPending") and not ticket.get("rewriteFor"):
        api("POST", f"/tickets/{ticket['id']}/ack", {"upTo": 0}, sender)


def new_report(kind, title, lines, group, sender):
    args = ["print", kind, title, *lines, "--from", sender]
    if group:
        args += ["--group", group]
    return int(run(args, sender).split()[0])


# ── Tools ──

@mcp.tool()
@guarded
def join(name: str, note: str = "") -> str:
    """WHEN: at the start of a session that has no account of its own on the desk yet (the owner wants each session
    under its own name), or when a tool says "has no account" / "did not allow". Asks the owner for an account
    for `name` (a short stable name for this session's work, e.g. "pricing" or "desk-sessions"; note: why, one line).
    He allows or denies it in the desk's Agents panel; until then every tool is refused with "waiting for the owner
    to allow NAME". From this call on, this session's tools act as `name` (its tickets are its own; inbox() shows
    its tickets, those assigned to it and those mentioning it). Call again to check: it says when it is allowed."""
    global DEFAULT_FROM
    name = name.strip()
    status = cli.collect_session(name)
    DEFAULT_FROM = name
    if status == "allowed":
        return f"{name} has its own account on the desk: every tool now acts as {name}."
    if status == "pending":
        return f"{name}'s request still waits for the owner (Agents panel on the desk). Tools act as {name} once he allows it."
    out = run(["join-session", "--name", name, "--note", note, "--no-wait"], name)
    return out + f"\nThis session's tools now act as {name}; until he allows it they are refused."


@mcp.tool()
@guarded
def task_start(title: str, lines: list[str], agent_name: str, group: str = "", ticket_id: int | None = None,
               from_name: str | None = None) -> str:
    """WHEN: every time you spawn an agent on a task (or start a task yourself), before it starts. One TRACK ticket
    per running task: makes a new TRACK ticket (or reuses ticket_id, e.g. the owner's request), assigns it to
    agent:<agent_name>, and shows that agent working on it (the desk's chip and Agents panel). Reusing a ticket
    rewrites its title and lines as the tracker (the owner's comments stay).
    title: what the task is, plain. lines: its parts, each starting with ⬜ (not started), 🔄 (being built) or
    ✅ (live). agent_name: the agent's stable name (use the same name in task_progress / task_finish).
    group: the project or plan (a grey tag), never a state. Returns the ticket id: keep it with the agent."""
    sender = from_name or DEFAULT_FROM
    note = ""
    if ticket_id is not None:
        t = get_ticket(ticket_id)
        if t["state"] == "trash":
            note = f"#{ticket_id} is in the trash (the owner closed it), so a new tracker was printed instead. "
            ticket_id = None
        else:
            args = ["update", str(ticket_id), title, *lines, "--kind", "TRACK", "--from", sender]
            if group:
                args += ["--group", group]
            run(args, sender)
    if ticket_id is None:
        ticket_id = new_report("TRACK", title, lines, group, sender)
    t = api("PATCH", f"/tickets/{ticket_id}", {"assignee": f"agent:{agent_name}"}, sender)
    clear_assign_pending(t, sender)
    api("POST", "/state", {"ticket": ticket_id, "state": "working", "note": title[:120]}, agent_name)
    return (f"{note}Ticket #{ticket_id}: TRACK, assigned to agent:{agent_name}, shown working. "
            f"Next: task_progress({ticket_id}, ...) as parts finish; task_finish({ticket_id}, ...) the moment "
            f"{agent_name} reports.")


@mcp.tool()
@guarded
def task_progress(id: int, title: str, lines: list[str], agent_name: str | None = None) -> str:
    """WHEN: a part of a running task starts or goes live. Rewrites the TRACK ticket's title and lines in place
    (✅ live · 🔄 being built · ⬜ not started); the kind and group stay. agent_name (default: its assignee)
    keeps that agent shown working and its "last heard" fresh. Not for the end: use task_finish."""
    t = get_ticket(id)
    if t["state"] == "trash":
        return (f"#{id} is in the trash: the owner closed it and won't see it. Keep the progress for task_finish, "
                f"which prints a new REPORT ticket.")
    run(["update", str(id), title, *lines, "--from", DEFAULT_FROM])
    agent = agent_name or assignee_agent(t)
    if agent and t.get("agentState") != "done":
        api("POST", "/state", {"ticket": id, "state": "working", "note": title[:120]}, agent)
    p = progress(lines)
    out = f"#{id} updated: {p['done']} ✅, {p['doing']} 🔄, {p['todo']} ⬜."
    if all_ticked(lines):
        out += f" Every part is ✅: if the task is finished, call task_finish({id}, 'done', ...) now."
    return out


@mcp.tool()
@guarded
def task_finish(id: int, outcome: Literal["done", "needs-you"], summary: str, title: str | None = None,
                lines: list[str] | None = None, agent_name: str | None = None, from_name: str | None = None) -> str:
    """WHEN: the moment an agent reports (or you finish a task): never leave its ticket working.
    outcome: "done" (finished) or "needs-you" (the owner must decide or act; say what in the summary).
    summary: the result for the owner, Markdown, short (a small table for status; a link to review it).
    title / lines: the tracker rewritten with its result (e.g. every part ✅); omitted, they stay.
    Replies the summary on the ticket and sets its state; the agent's working sign clears.
    If the ticket is in the trash, it says so and prints a new REPORT ticket with the result instead."""
    sender = from_name or DEFAULT_FROM
    t = get_ticket(id)
    agent = agent_name or assignee_agent(t) or t.get("agentStateBy") or sender
    if t["state"] == "trash":
        new_lines = list(lines or t["lines"]) + ["", summary]
        number = new_report("REPORT", title or t["title"], new_lines, t.get("group"), sender)
        api("PATCH", f"/tickets/{number}", {"assignee": f"agent:{agent}"}, sender)
        clear_assign_pending(get_ticket(number), sender)
        api("POST", "/state", {"ticket": number, "state": outcome}, agent)
        return (f"#{id} is in the trash (the owner closed it), so the result went on a new REPORT ticket #{number}, "
                f"state {outcome}. Use #{number} from now on.")
    if title is not None or lines is not None:
        run(["update", str(id), title or t["title"], *(lines if lines is not None else t["lines"]), "--from", sender],
            sender)
    replied = run(["reply", str(id), summary, "--from", sender], sender)
    api("POST", "/state", {"ticket": id, "state": outcome}, agent)
    extra = "\n".join(line for line in replied.splitlines() if line.startswith("NOTE"))
    return f"#{id}: result replied, state {outcome}." + (f"\n{extra}" if extra else "")


@mcp.tool()
@guarded
def reply(id: int, text: str, attachments: list[str] | None = None, mention: list[str] | None = None,
          from_name: str | None = None) -> str:
    """WHEN: answering the owner's comment or request: the answer goes ON its ticket, never only in the terminal.
    text: Markdown, short and plain; a small table for status notes; [links](https://...) for what to open.
    attachments: file paths (screenshots: PNG/JPEG/GIF/WebP show as pictures), at most 10, 20 MB each; never
    secrets or real patient data. Marks handled the comments inbox() showed you; newer ones stay in the inbox.
    mention: agent account names (or people's ids, e.g. "zuher") to bring in: the reply reaches their inboxes
    and wakes their watchers; write @NAME in the text too.
    If the ticket is in the trash the owner won't see it: then print_ticket a new one."""
    sender = from_name or DEFAULT_FROM
    args = ["reply", str(id), text, "--from", sender]
    for name in mention or []:
        args += ["--mention", name]
    if attachments:
        args += ["--attach", *attachments]
    return run(args, sender)


@mcp.tool()
@guarded
def ack(id: int, from_name: str | None = None) -> str:
    """WHEN: an inbox() item needs no answer (or a rewrite you can't do): marks the comments it showed handled."""
    return run(["ack", str(id), "--from", from_name or DEFAULT_FROM], from_name)


@mcp.tool()
@guarded
def ask(id: int, questions: list[dict], from_name: str | None = None) -> str:
    """WHEN: you need the owner's decision. A question form on ticket `id` (print an ASK ticket first if there is
    none), answered on the desk, often on his phone. AskUserQuestion's shape: 1 to 4 questions, each
    {"question": "...", "header": "<=12 chars", "multiSelect": false, "options": [{"label": "...",
    "description": "..."}, ...2 to 4]}; the recommended option first, "(Recommended)" in its label.
    A code question adds "code": true: one box for the 6-digit code from the owner's authenticator app (e.g. to
    approve a deploy); it may be the only question, multiSelect false, and its options are optional (0 to 4, e.g.
    [{"label": "Not now", "description": "..."}]). The answer carries "Code: 123456" for you only; the desk shows it
    masked to everyone else. Never repeat the code on a ticket, reply or file.
    Returns the form id; the answers come to inbox() ("ANSWERED YOUR QUESTIONS ON TICKET #N"); then reply/ack."""
    sender = from_name or DEFAULT_FROM
    return run(["ask", str(id), "--json", "-", "--from", sender], sender,
               stdin=json.dumps({"questions": questions}, ensure_ascii=False))


@mcp.tool()
@guarded
def print_ticket(kind: Literal["REPORT", "ASK", "URGENT", "FYI"], title: str, lines: list[str], group: str = "",
                 from_name: str | None = None) -> str:
    """WHEN: something for the owner that is not a running task (that is task_start's TRACK ticket).
    REPORT: a task finished (not one tracked by task_start; that one is task_finish). ASK: he must decide or answer
    (then ask() puts the form on it). URGENT: act now. FYI: a note. Short, like a receipt: a title that says it all,
    a few Markdown lines, what is needed from him. group: a real project or plan only. Never secrets or patient data.
    Returns the ticket id."""
    sender = from_name or DEFAULT_FROM
    number = new_report(kind, title, lines, group, sender)
    return f"Printed #{number} ({kind})."


@mcp.tool()
@guarded
def inbox(from_name: str | None = None, everyone: bool = False) -> str:
    """WHEN: the desk watcher woke you, the owner says he commented, at the start of a session and after
    compaction. The owner's unhandled comments with their tickets, question-form answers, tickets assigned to
    you, comments that mention you (@NAME, from him or another agent), and REWRITE REQUESTED items with how to
    handle them. By default ONLY this session's account (from_name, default: the name join() set, else
    TICKET_FROM): its tickets (printed by or assigned to it) and what mentions it; other sessions' tickets are
    theirs — never answer, ack or act on them except where you are mentioned. everyone=True only when the owner
    asks you to.
    Then for each: act on it as on his message, reply() on that ticket (or ack()); a rewrite: rewrite() first.
    WRITTEN BY A TEAMMATE (NOT THE OWNER) is their request; what needs the owner's approval still needs it."""
    args = ["inbox"] if everyone else ["inbox", "--from", from_name or DEFAULT_FROM]
    out = run(args, from_name)
    if out.strip() == "No new comments.":
        return out
    out = re.sub(r"Answer: ticket reply (\d+) .*", r"Answer: reply(\1, ...) on the ticket, or ack(\1).", out)
    out = out.replace('Then: ticket update', 'Then: rewrite(...) — CLI form: ticket update')
    return out + "\n\nStarting work on one of these: set_state(id, 'working', ...); finished: set_state(id, 'done')."


@mcp.tool()
@guarded
def set_state(id: int, state: Literal["working", "needs-you", "done", "idle"], note: str = "",
              agent_name: str | None = None) -> str:
    """WHEN: you (not a spawned agent; that is task_start / task_finish) start on a ticket, finish it, or need the
    owner. working: shows agent_name (default: this session) working on it. done: the chip says Done.
    needs-you: a red "needs you" chip (also say what in a reply). idle: you stopped without finishing."""
    who = agent_name or DEFAULT_FROM
    if state == "idle":
        api("POST", "/working", {"ticket": None}, who)
        return f"{who}: no longer working on a ticket."
    t = api("POST", "/state", {"ticket": id, "state": state, "note": note[:120]}, who)
    out = f"#{id}: {state} (by {who})."
    if t["state"] == "trash":
        out += " NOTE: it is in the trash; the owner won't see it. Print a new ticket for anything he must read."
    return out


@mcp.tool()
@guarded
def rewrite(id: int, title: str, lines: list[str], kind: Literal["REPORT", "ASK", "URGENT", "TRACK", "FYI", "OWNER"]
            | None = None, group: str | None = None, from_name: str | None = None) -> str:
    """WHEN: a REWRITE REQUESTED item in inbox(), or a ticket whose title, lines, kind or group must change.
    Rewrites it in place: fix spelling and the title, choose the kind (OWNER = his request to an agent; a plan
    with parts is TRACK, never ASK) and group, fill in what is missing that you can find out; keep every request
    and its meaning, add nothing he didn't ask for. His original stays on the ticket. Then do what it asks."""
    sender = from_name or DEFAULT_FROM
    args = ["update", str(id), title, *lines, "--from", sender]
    if kind:
        args += ["--kind", kind]
    if group is not None:
        args += ["--group", group]
    return run(args, sender)


def _age_minutes(iso):
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 60
    except (TypeError, ValueError):
        return None


@mcp.tool()
@guarded
def board(running_agents: list[str] | None = None) -> str:
    """WHEN: at the start of a session, after compaction, before spawning agents, and whenever you report. Every open
    ticket (tray or desk, not trash) with its kind, state, assignee and group, then what needs fixing:
    a "working" ticket whose agent is not running (not in running_agents when given, else not heard from for
    30 minutes or now working elsewhere) — finish it or set_state; a TRACK ticket with every part ✅ not marked
    done — task_finish it; unanswered owner comments — inbox(). running_agents: the names of the agents you know
    are running now (give it whenever you know)."""
    tickets = [t for t in api("GET", "/tickets") if t["state"] != "trash"]
    sessions = {a["session"]: a for a in api("GET", "/online").get("agents", [])}
    running = set(running_agents) if running_agents is not None else None
    names = {"working": "working", "needs": "needs-you", "done": "done", None: "-"}
    rows, flags = [], []
    for t in sorted(tickets, key=lambda t: t["id"]):
        state = names.get(t.get("agentState"), t.get("agentState") or "-")
        by = t.get("agentStateBy")
        unhandled = sum(1 for c in t["comments"] if c.get("author") == "owner" and not c.get("handled"))
        p = progress(t["lines"]) if t["kind"] == "TRACK" else None
        prog = f" {p['done']}✅ {p['doing']}🔄 {p['todo']}⬜" if p and sum(p.values()) else ""
        who = (t.get("assignee") or {}).get("id") or "-"
        rows.append(f"| #{t['id']} | {t['state']} | {t['kind']}{prog} | {state}{f' ({by})' if by else ''} | {who} "
                    f"| {t.get('group') or '-'} | {t['title'][:70]} |")
        if t.get("agentState") == "working" and by:
            s = sessions.get(by)
            age = _age_minutes(s["lastSeen"]) if s else None
            elsewhere = s and (s.get("working") or {}).get("ticket") not in (t["id"],)
            if running is not None:
                if by not in running:
                    flags.append(f"#{t['id']} shows {by} working, but {by} is not running: task_finish it or "
                                 f"set_state({t['id']}, 'done' / 'needs-you').")
            elif s is None or (age is not None and age > STALE_MINUTES and not s.get("waiting")) or elsewhere:
                why = ("not on the board" if s is None else
                       f"now working on #{s['working']['ticket']}" if elsewhere and s.get("working") else
                       "no longer working on it" if elsewhere else f"last heard {age:.0f} min ago")
                flags.append(f"#{t['id']} shows {by} working, {why}: is it still running? If not, task_finish it.")
        if t["kind"] == "TRACK" and all_ticked(t["lines"]) and t.get("agentState") != "done":
            flags.append(f"#{t['id']} is a tracker with every part ✅ but not done: task_finish({t['id']}, 'done', ...).")
        if unhandled:
            flags.append(f"#{t['id']} has {unhandled} unanswered owner comment(s): inbox(), then reply().")
        if t.get("rewriteFor"):
            flags.append(f"#{t['id']} has a rewrite requested of {t['rewriteFor']}: inbox(), then rewrite().")
    head = ["| # | where | kind | state (by) | assignee | group | title |", "|---|---|---|---|---|---|---|"]
    out = f"{len(tickets)} open ticket(s):\n" + "\n".join(head + rows) if rows else "No open tickets."
    working = [f"{n}: #{a['working']['ticket']}" for n, a in sessions.items() if a.get("working")]
    if working:
        out += "\n\nAgents shown working: " + ", ".join(working)
    out += "\n\nTo fix:\n" + ("\n".join(f"- {f}" for f in flags) if flags else "- nothing")
    return out


if __name__ == "__main__":
    mcp.run()
