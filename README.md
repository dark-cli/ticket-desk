# Ticket Desk

A virtual receipt printer and desk for one person working with AI agents. Agents print tickets; they arrive with a printing sound and a notification. You crumple them into the trash or keep them on your desk, and you can comment on one for the agent to read.

Local only: the server binds to 127.0.0.1, with no login and no outside services. Python with one library (aiohttp: HTTP and WebSocket on one port), one HTML page, SQLite in `data/` (git-ignored).

**Open:** http://127.0.0.1:4747 and click "Switch on sound and notifications" once.

## Run

It runs as a systemd user service:

    systemctl --user status ticket-desk
    systemctl --user restart ticket-desk

To install it on a new machine, copy `ticket-desk.service` to `~/.config/systemd/user/` and run `systemctl --user enable --now ticket-desk`.

It needs a venv with aiohttp, which the service uses: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`.

By hand: `.venv/bin/python server.py`. The page gets each new ticket, comment, reply and move over a WebSocket at `/ws`, catches up by last-seen id when it reconnects, and polls every 10 s as a safety net; LIVE or OFFLINE on the printer shows the connection. The server logs connections and pushes (ids only): `journalctl --user -u ticket-desk`. `TICKET_DESK_PORT` and `TICKET_DESK_DATA` change the port and the data folder. The CLI's `TICKET_DESK_URL` points it at another port.

## CLI: `bin/ticket`

    ticket print KIND "Title" "Line" "Line"... [--from NAME]   # KIND: URGENT, ASK, DONE, FYI; prints the id
    ticket inbox [--from NAME]                                 # the owner's unhandled comments, with their tickets
    ticket inbox --wait [--from NAME]                          # block until a comment arrives, print it, exit
    ticket reply ID "text"                                     # answer on the ticket, marks its comments handled
    ticket ack ID                                              # mark its comments handled, no reply

`inbox --from NAME` keeps to tickets printed with that `--from` name. The command exits non-zero with a clear message if the server isn't running.

## On the page

Tickets copy the real 80 mm printer's layout (`~/.claude/claude-print.py`) at 1 printer dot = 0.625 CSS px. "Hear the sounds" plays each sound; the levels and pitches to tune are the constants above the sound functions in `index.html`. The server reads `index.html` once at startup, so restart the service to publish a change to the page.

Drag a ticket anywhere on the desk, or into the bin. Click a ticket to bring it to the front and comment (Ctrl+Enter sends). Every action also has a button. On a phone, drag by the ticket's header. Click the bin to restore tickets or delete them for good.
