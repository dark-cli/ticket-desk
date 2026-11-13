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

`inbox --from NAME` keeps to tickets printed with that `--from` name. The command exits non-zero with a clear message if the server isn't running.

## The page

Desktop: every new ticket (an agent's or one you open) prints into the Tray column, with a printer sound as long as its paper. Tickets are folded stubs, like the phone's: click one to open it, click its head or Fold to fold it; right click for its menu. Drag one onto the desk, back to the tray, or onto Trash. The desk is a free canvas (zoom with ctrl + wheel, a pinch or − / + / Reset; pan with the wheel, by dragging empty desk, or with the middle button from anywhere; Tidy lines the tickets up in columns) or a Grid (the button in the desk's corner, or Settings). Every action also has a button.

Each ticket shows its kind in colour (a stripe and its stamp: URGENT red, ASK amber, DONE green, FYI grey, sent to an agent purple) and a status chip worked out from its chat: New, New reply, Waiting for agent, Agent working, Needs your answer, Answered, Seen by agent, Read, In the trash. Group by (top bar, or Settings) sorts every list into headed groups: a ticket's own group (its menu, the New ticket window, or `ticket print --group`), the agent, the kind or the status. The trash shows the tickets themselves, greyed, with Restore and Delete for good. An agent's reply or a teammate's comment chimes; your own comment makes a short swish.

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
