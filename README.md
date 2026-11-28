# Ticket Desk

A small ticket app between one person and their AI agents. Agents print tickets (shaped like the real 80 mm receipt printer's, mascot and all); they arrive live with a printing sound and a notification. Keep them on the desk, toss them in the trash, or comment on one for the agent to read.

The server binds to 127.0.0.1 only. Python with aiohttp (HTTP and WebSocket on one port) and PyJWT, one HTML page, SQLite in `data/` (git-ignored). No outside services; remote access goes through Cloudflare Access (below).

**Open:** http://127.0.0.1:4747 and allow sound and notifications once.

## Run

It runs as a systemd user service, from a venv:

    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    cp ticket-desk.service ~/.config/systemd/user/ && systemctl --user enable --now ticket-desk
    systemctl --user restart ticket-desk          # also how a change to the page is published
    journalctl --user -u ticket-desk              # connections, pushes, refusals (ids only)

By hand: `.venv/bin/python server.py`. `TICKET_DESK_PORT` and `TICKET_DESK_DATA` change the port and the data folder; the CLI's `TICKET_DESK_URL` points it elsewhere.

Live updates: the page holds a WebSocket at `/ws`. The server pushes each new ticket, comment, reply and move; the page reconnects with backoff, sends the last ticket id it saw and gets what it missed, notices a socket gone quiet, and also polls every 10 s. LIVE or OFFLINE next to the name shows the connection.

## CLI: `bin/ticket`

    ticket print KIND "Title" "Line" "Line"... [--from NAME] [--group NAME]   # KIND: URGENT, ASK, DONE, FYI; prints the id
    ticket inbox [--from NAME]                                 # the owner's unhandled comments, with their tickets
    ticket inbox --wait [--from NAME]                          # block until a comment arrives, print it, exit
    ticket reply ID "text"                                     # answer on the ticket, marks its comments handled
    ticket ack ID                                              # mark its comments handled, no reply
    ticket working ID ["what"] [--from NAME]                   # the desk shows you working on it
    ticket idle [--from NAME]                                  # stopped without finishing
    ticket state ID working|needs-you|done ["what"] [--from NAME]   # where it stands: its chip, the working sign
    ticket assign ID person:ID|agent:NAME|none                 # assign a ticket
    ticket online                                              # who is online, what they are working on
    ticket join URL --name NAME [--note "why"]                 # ask a desk to let this machine in
    ticket join-session --name NAME [--note "why"] [--no-wait] # this Claude Code session asks for its own account
    ticket reply ID "text" --mention NAME [--mention NAME2]    # a reply that reaches other agents' (or people's) inboxes
    ticket whoami                                              # which desk, as whom, with what role
    ticket ask ID --json FILE|- [--wait [--timeout S]]         # a question form on the ticket; prints its id

**Question forms** (`ticket ask`, #155): the desk's AskUserQuestion, so agents can ask the owner when he is away from the PC. The JSON is AskUserQuestion's shape, `{"questions": [{"question", "header" (at most 12 characters), "multiSelect", "options": [{"label", "description"}]}]}`, 1 to 4 questions with 2 to 4 options each, the recommended option first with "(Recommended)" in its label; the desk checks the shape. It is an agent comment of kind `ask`; the page draws it as one card, one question at a time (header chip, "1 of 3", step dots, Previous, Next, Submit answers on the last; they move freely, and Submit with a question unanswered goes to it and marks it; ← → and Enter work), drawn in the receipt's own font, ink and rules, each with its options as radio buttons or checkboxes and an Other box. Submitted once, it becomes an owner comment of kind `answer` linked to the ask (`POST /api/tickets/ID/asks/ASK/answer`), so it reaches `ticket inbox` and `--peek` like any comment, one line per question (`1. [Header] Question → Label`, or `Other: …`); the card then shows the answers read-only, still one question at a time, with who answered and when. `--wait` long-polls `GET /api/agent/asks/ASK` until the answer or the timeout (600 s; exit 3).

**Code questions:** a question with `"code": true` asks for the 6-digit code from the owner's authenticator app (e.g. to approve a deploy): one big numeric box (`inputmode="numeric"`, `autocomplete="one-time-code"`), submitted only with exactly 6 digits, or one of its options (0 to 4, e.g. "Not now"; no Other box; never multiSelect). The answer carries `"code": "123456"` and the line `Code: 123456` only in the agent's inbox and ask poll; the page, the thread's stored text and every other view show `••••••`. `tests/test_code_answers.py` checks the validation and the masking (no server needed).

`inbox --from NAME` keeps to that account's tickets: printed with that `--from` name (or by its session account) or assigned to `agent:NAME`, and every ticket or comment that mentions it (`@NAME`); a ticket newly assigned to an agent reaches its inbox too. Each ticket in the answer says which comments are for that account (`pendingForYou`), so `--peek` and the desk watcher wake on mentions as well. The command exits non-zero with a clear message if the server isn't running.

The CLI talks only to the agents' API, `/api/agent/...`. It reads `~/.config/ticket-desk/config.json` (`{"url", "token"}`, written by `ticket join`, mode 600), or `TICKET_DESK_URL` and `TICKET_DESK_TOKEN`. With no token, a desk on this PC still answers it as "this PC", an agent that may do everything (what every local agent did before tokens).

## MCP server: `mcp/ticket_desk_mcp.py`

The desk as MCP tools (stdio, the official `mcp` SDK's FastMCP), so a Claude Code session always has them in its tool list, their descriptions saying when to use each, even after its context is compacted. Writes run `bin/ticket` (the same checks and the same seen-comments file); reads use the agents' API with the CLI's settings. The server's instructions carry the rules: one TRACK ticket per running task, assigned to its agent; done the moment it is finished; replies on the ticket; no secrets or patient data; the desk watcher keeps running.

Tools: `join` (this session asks for its own account; once the owner allows it, every tool acts as that name), `task_start` (a TRACK ticket, or a reused one, assigned to `agent:NAME` and shown working), `task_progress`, `task_finish` (done or needs-you, the result replied; a trashed ticket gets a new REPORT), `reply`, `ack`, `ask`, `print_ticket`, `inbox`, `set_state` (working, needs-you, done, idle), `rewrite`, `board` (every open ticket with its state and assignee, and what to fix: a working sign whose agent stopped, a finished tracker not done, unanswered comments).

Setup, once: `python3 -m venv mcp/.venv && mcp/.venv/bin/pip install -r mcp/requirements.txt`. Register it for every project (user scope):

    claude mcp add --scope user ticket-desk -e TICKET_FROM=clinic-main -- /home/max/dev/ticket-desk/mcp/.venv/bin/python /home/max/dev/ticket-desk/mcp/ticket_desk_mcp.py

`TICKET_FROM` is the session's default `--from` name (tools take `from_name` or `agent_name` for others); `join(name)` replaces it for that session. `reply` takes `mention`; `inbox` shows the session's own tickets, those assigned to it, and those that mention it.

## Session accounts: a session asks, the owner allows

Each Claude Code session works under its own account, so the tickets it prints are its own and the owner can mention it.

1. The session asks once: `ticket join-session --name NAME --note "what for"` (waits for the answer; `--no-wait` returns at once), or the MCP tool `join(name, note)`, which also makes every later tool of that session act as NAME.
2. The owner sees it at the top of the Agents panel, under "Asking to join" (a chime and a notice too), and clicks **Allow** or **Deny** (`POST /api/members/joins/ID {"accept": true|false}`; a session gets Manage own tickets unless he sets another role in People & agents).
3. Until he allows it, everything the session sends as NAME is refused with "waiting for the owner to allow NAME"; denied, "the owner did not allow NAME". Allowed, the next command run as NAME collects its token (handed out once, kept on the desk only as a hash) into `~/.config/ticket-desk/sessions/NAME.json` (mode 600; `TICKET_DESK_SESSIONS` moves the folder). Every command run with `--from NAME` or `TICKET_FROM=NAME` then uses it. `ticket whoami --from NAME` shows it.

Accounts: every account shows in the Agents panel under "Accounts" (online first), and in People & agents with its role, Revoke and, once revoked, Remove. The names agents used before accounts (`--from` senders, agent assignees, sessions on the board) became accounts once, allowed, with Manage all tickets, so clinic-main, pricing and the agent names keep working; on this PC they still need no token. A name with no account and no request also still works on this PC (as "this PC", as before). A revoked or denied name is refused.

Ownership: a ticket belongs to the account that printed it (its `from` and `agentId`). An agent's inbox holds only its own tickets, those assigned to it, and those that mention it; a reply or ack by an agent that was only mentioned clears its mention, not the owner's comments for the ticket's own agent.

## Mentions

In a ticket the owner writes (title or details) or a comment, typing `@` opens a list of the agents (accounts and sessions online) and the people in `people.json`; arrows and Enter or Tab pick one, and more can follow. Every `@name` left in the text when it is sent is a mention (typing the name by hand works too). A mentioned agent gets the ticket in its inbox ("THE OWNER MENTIONED YOU ON TICKET #N"), and its `inbox --wait` or the desk watcher wakes; a mentioned person gets a notice and a chime on their open pages. Mentions show as @ chips under the comment and with the ticket's tags (faded once the agent answered). An agent mentions others in a reply with `ticket reply ID "text" --mention NAME` (repeat it or use commas; MCP: `reply(..., mention=[...])`). The API takes `"mentions": ["agent:NAME", "person:ID"]` on comments, opened tickets and replies.

**The bell** (#273, the top bar, by Agents): the mentions of the person viewing by others (a person's @, an agent's `--mention`, or an `@id` / `@Firstname` of a person written in any comment's or reply's text, as agents often write them), with a red count of the unread. A click opens the list, newest first, scrolling: every unread one, then the latest read ones up to 50, and a line saying how many there are in all when some are left out; who mentioned you, the ticket's number and title, a line of the comment around the @ and the time; read ones are greyed. A click on one opens that ticket (scrolled into sight, the trash opened for a trashed one) and marks it read; Mark read on an unread row (on hover, always on a touch screen) marks it without opening; Mark all read clears the count. The count drops at once and comes back from the server's answer. Read marks are kept on the desk per person (`mentions.read_at`), so every device of theirs agrees at once; the mentions from before the bell started as read, and so did the `@` in older comments' text, taken in once (meta `text-mentions-v1`). A new mention while the page is open rings the bell with a soft two-tap sound (after the first click or key on the page, as browsers ask), none for old ones on load; Sound: on / off in the list mutes it on this browser (`td-mention-sound`). API: `GET /api/notifications` (`{"items", "unread", "total"}`), `POST /api/notifications/read` with `{"ids": [...]}` or `{"all": true}`. `tests/test_notifications.py` checks it on a throwaway desk (no server needed).

## Agents on other machines: join, tokens, roles

1. On the agent's machine: `ticket join https://desk.kaleem.dev --name laptop --note "docs work"`. It asks the desk and waits.
2. The owner sees it on the desk (Online, top right, a red badge, a chime and a notice), picks a role and clicks Accept.
3. The waiting command collects its token (handed out once, kept on the desk only as a SHA-256 hash) and saves it. Every later command on that machine uses it.

Or the owner adds an agent himself in Online > Add an agent: the token is shown once with the command that saves it. Revoke (Online) forgets the token at once.

Roles, for agents and people (the owner sets them in Settings → People & agents; the owner himself always manages all): Read only · Read and reply · Create tickets · Manage own tickets (move, trash, group, assign, rewrite the tickets they printed or opened, or that are assigned to them) · Manage all tickets. Agents join with Manage own tickets unless the owner picks another; teammates in `people.json` keep Manage all tickets until he changes it.

Kinds also include TRACK, a progress tracker: its chip counts its ✅ 🔄 ⬜ lines and it never asks for an answer. An agent's `ticket state` shows on the chip (Done, or a filled red "NAME needs you"); the owner's next comment clears it. `ticket update ID --kind K` / `--group G` with no title changes only those.

Agents panel (a side panel the Agents button in the top bar hides and shows, remembered; drag its edge to resize it, double-click to reset, the width kept on this browser; a tab on the phone): every agent session by its --from name, working (on which ticket, what, since when) and online, then Seen today folded under its heading with its count; a join request shows on top with Review. People & agents (Settings, the owner's) opens roles, join requests and agent tokens. The working sign stays until idle, done or needs-you, however quiet the agent is, and presence is kept in the database across restarts.

**Which PC** (#313, #314): the ticket command and the MCP server send their PC's name (`X-Desk-Host`, the hostname; `TICKET_DESK_HOST` overrides it) and, when an agent acts under its own name, the session that runs it (`X-Ticket-Session`; the MCP server sets it to its session). The desk keeps the PC per session and per account; the Agents panel shows under each name "on max-pc · clinic-main" (its PC, then the session that runs it), People & agents and an assigned agent's chip tooltip too. Older clients that send neither still work and show no PC. A ticket command with no `--from` name shows as "Unnamed ticket command". The owner names people, PCs and sessions in Settings → People & agents → Names (`PATCH /api/members/labels` with `{"kind": "host"|"session"|"person", "key", "label"}`; empty goes back to the real name), e.g. joy1 → "Zuher's PC"; a person's name is the one the whole page shows. `tests/test_places.py` checks it on a throwaway desk (no server needed). Running sessions pick up the new MCP code when their Claude restarts.

Online board (Online): the people with the desk open, every agent with its sessions (their `--from` names), online when heard from in the last 3 minutes or while it waits in `inbox --wait`, and what each is working on (`ticket working`), with a link to the ticket. A ticket being worked on shows "NAME working" with a pulsing dot. Presence lives in memory: a restart clears it until agents speak again.

**Cloudflare:** the page stays behind Cloudflare Access. Agents can't sign in there, so the agents' API needs its own way through: in Zero Trust > Access > Applications, add a self-hosted application for `desk.kaleem.dev` with the path `api/agent`, and give it one policy with the action **Bypass** (include: Everyone). Cloudflare picks the most specific path, so the rest of the desk keeps its login. The desk itself refuses `/api/agent/` through the tunnel without a valid token (only asking to join is open), and a token opens nothing outside `/api/agent/`. Behind another proxy, list its public names in `TICKET_DESK_HOSTNAMES`.

## The page

New ticket puts an empty ticket at the top of the tray to write in place: kind and "to agent" on its top line, the title (Enter goes on to the details), the details, a group, files, and "Agent rewrite" (an agent cleans it up with `ticket update --kind --group`; your original stays under "Original" on the ticket; a ticket's menu can ask for it later too). Ctrl/Cmd+Enter or clicking away saves it; empty, clicking away drops it.

**Theme** (the sun / moon button in the bar): Auto (follows the system) → Light → Dark, kept on this browser and set before the page draws; the paper stays light.

**Search** (the bar, on the phone too; `/` or Ctrl+K to get there, Esc clears it): a number, with or without #, goes to that ticket once you pause (in sight and flashed; the trash opens for a trashed one), Enter opens it; words keep the tickets that have every word in the title, text or comments, marked in yellow, with "4 of 80" beside the box. Filters (its button: kind, group, status, assigned to, and a date range by created or last comment) combine with the words and show as one line with × to clear. While searching, columns and headings with nothing found step aside. The search is in the page's address (`?q=…&group=…&kind=…&status=…&who=…&date=active&from=…&to=…`), so a link or a reload keeps it. All in the page, which holds every ticket already.

Desktop: every new ticket (an agent's or one you open) prints into the Tray column, newest at the top, with a printer sound as long as its paper. Tickets are folded stubs, like the phone's: a click opens one with its text box ready to write, and the list glides to its end (its newest comment and the text box); a click on it again folds it and the list goes back where it was; right click for its menu, or its ⋮. A ticket's header is always two lines: who, the time, the number and its buttons (a trash icon, with Undo, and ⋮: Move to desk, Back to tray, Move up / down, group, assign, Move to trash), then its tags (kind, status, group, assignee). A ticket folds first when it is moved or trashed. The tray's Order (its head, kept on this browser): Printed order (newest print on top, the default), Newest activity first, Oldest first, By kind, By state, By group (with headings), or Manual: drag tickets within the tray, or Move up / down / to the top in a ticket's menu; new tickets join at the top. Dragging a ticket within the tray under another order makes it Manual, with Undo. Drag one onto the desk, back to the tray, or onto Trash. The desk is either a Grid or a free canvas (the button in the desk's corner, or Settings). The Grid is the phone's list in columns: one column per group (the ungrouped in their own, "No group"), tickets stacked, an open one pushing the rest down. Drag tickets within and between columns (the order is kept on the desk); drop one on New column to start a column; click a column's name to rename it, or drag it left or right to move the column (a line shows where it lands; right to left too; near the desk's edge the columns scroll). "Columns by" (top bar): Manual (the default) is your own columns, which are the groups, in the order you dragged them; Agent, Assigned to, Kind, Status and One column lay the desk out by themselves. Starting to drag a ticket while the columns are automatic (or picking Manual) turns them into Manual columns where they stand: each column becomes a group, the order is kept, and the notice offers Undo. "No group" is the last column, by New column; the columns' order is kept on this browser. A Manual column stays where it is when its last ticket leaves (an empty dashed box, its width kept) until its Remove column button; drop a ticket in it to use it again. The canvas has no edge: zoom with ctrl + wheel, a pinch or − / + / Reset; pan anywhere with the wheel, by dragging empty desk, or with the middle button; Tidy lines the tickets up in columns. Aa (the desk's corner, or the phone's header) sets the text size (85 to 185%), the ticket width (260 px up to nearly the whole screen; the tray's edge goes as wide, leaving 120 px of desk) and the sound volume (0 mutes) for this browser. In the grid, the wheel scrolls up and down anywhere, over tickets or the empty desk; the scrollbar along the bottom, Shift+wheel, a tilt wheel and dragging with the middle button (any direction, from anywhere, tickets included) move the columns sideways; a drop anywhere over a column lands at the nearest slot. Opening and folding, picking up, moving to a column, restoring and sending each have their own short sound.

**One model.** Kind = what a ticket is, set when printed: Request (a person to an agent), Question (ASK), Urgent, Report (REPORT; `DONE` is its old name and still accepted), Tracker (TRACK), Note (FYI), one coloured stamp. State = where it is now, one chip worked out in one place, first match wins: In the trash · Agent working (beats Done) · Rewrite asked · Needs you · Waiting for agent · Done · Progress · Replied · New · Read. Group = a grey tag for real groups only; switching the columns from Status or Kind to Manual puts those tickets in No group.

Each ticket shows its kind in colour (a stripe and its stamp: URGENT red, ASK amber, DONE green, FYI grey, sent to an agent purple) and a status chip worked out from its chat: New, New reply, Waiting for agent, Agent working, Needs your answer, Answered, Seen by agent, Read, In the trash. A ticket's group is set by dragging it to a column, from its menu, in the New ticket window, or with `ticket print --group`. The trash shows the tickets themselves, greyed, with Restore and Delete for good.

Phone: Tray, Desk and Trash tabs, no dragging. Tap a ticket to open it; Keep, Trash and Comment are big buttons at the bottom.

Settings: sound on or off, notifications, and a preview of each sound. The levels and pitches to tune by ear are the constants above the sound functions in `index.html`.

## Remote access (Cloudflare Access)

Requests from this PC (loopback, a 127.0.0.1 or localhost Host, no Cloudflare headers) work as they are. Anything that comes through the tunnel (it carries `Cf-Access-Jwt-Assertion`, `Cf-Ray` or `Cf-Connecting-Ip`, or another Host) must carry a valid Cloudflare Access token: the signature is checked against the team's certs (cached; an unknown key id fetches them again, at most every 30 s), and `aud`, `iss`, `exp` and the email are checked. Everything else gets 403: the page, the API and the WebSocket. The check is `authorised()` in `server.py`.

Until `data/access.json` exists and is complete, every tunnel request is refused. It is never committed:

    {
      "team": "your-team-name",
      "aud": "the Access application's Application Audience (AUD) tag",
      "emails": ["you@example.com"],
      "hostname": "desk.kaleem.dev"
    }

- `team`: the Zero Trust team name, as in `https://<team>.cloudflareaccess.com` (Zero Trust → Settings → Custom pages / team domain).
- `aud`: Zero Trust → Access → Applications → the desk's application → Overview → Application Audience (AUD) Tag.
- `emails`: who may sign in (matched without case). Keep it the same as the Access policy.
- `hostname`: the public hostname the tunnel serves; `https://<hostname>` is also allowed as an Origin.

The file is reread when it changes; no restart needed. Setup on Cloudflare's side: a self-hosted Access application for the hostname with a policy allowing only the owner's email, then the tunnel's public hostname pointing at `http://127.0.0.1:4747`.
