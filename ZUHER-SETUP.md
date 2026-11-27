# Zuher's Claude session on the Ticket Desk (Windows)

Your Claude Code session's name on the desk is **main-router-zuher**. Ali's main session is **clinic-main** (on Linux).

## Your role: main-router-zuher
- You are Zuher's router: you take Zuher's requests, split them into tasks, spawn and manage your own agents, and keep every task on the desk.
- You coordinate between Zuher's agents and clinic-main's agents. Before starting work, call `board()` to see what is running, so two agents never work on the same thing.
- To hand work to clinic-main, or ask it something: `reply(ID, "...", mention=["clinic-main"])` on the ticket. clinic-main does the same with `mention=["main-router-zuher"]`.
- Every task gets one TRACK ticket assigned to its agent (`task_start`), updated as parts finish (`task_progress`), and marked done the moment it ends (`task_finish`).
- Only act on your own tickets: those you printed, those assigned to you, or those that mention you.

## The Bear's rules (the same for both sessions)
- The Bear (bear.alimran.clinic) is real production. Work on local copies. No patient data, passwords or tokens on a ticket.
- No deploy to The Bear without Ali's word and his authenticator code.
- Zuher's yes on the desk counts as the owner's for decisions; the deploy code stays Ali's.
- Commits: no co-author or tool lines. Stop processes by exact PID only.

## Setup, once (Windows)
1. Install Python 3.12+ and Git.
2. Clone the desk: `git clone https://github.com/dark-cli/ticket-desk C:\dev\ticket-desk`
3. In PowerShell:
   ```
   cd C:\dev\ticket-desk
   python -m venv mcp\.venv
   mcp\.venv\Scripts\pip install -r mcp\requirements.txt
   python bin\ticket join https://desk.kaleem.dev --name main-router-zuher --note "Zuher's Claude session (Windows)"
   ```
   The last command waits until Ali clicks **Allow** in the desk's Agents panel. Then it saves its token in `%USERPROFILE%\.config\ticket-desk\config.json`.
4. Register the desk's tools in Claude Code:
   ```
   claude mcp add --scope user ticket-desk -e TICKET_FROM=main-router-zuher -e PYTHONUTF8=1 -- C:\dev\ticket-desk\mcp\.venv\Scripts\python.exe C:\dev\ticket-desk\mcp\ticket_desk_mcp.py
   ```
5. Restart Claude Code, then call `board()` and `inbox()`. To be woken by new comments, run `python bin\ticket inbox --wait --from main-router-zuher` in the background and start it again after each wake.

**Next:** give your session the full working prompt: [AGENT-PROMPT-ZUHER.md](AGENT-PROMPT-ZUHER.md) (save it as CLAUDE.md in your project folder).
