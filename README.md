# Agents dashboard

A live view in your browser of a [Claude Code](https://claude.com/claude-code) session and its subagents, with a history of past chats.

- The main session's plan, current step and recent activity
- A card for each helper that is working, quiet, sent back, failed or may need you
- Closed helpers and the session's earlier plans, kept out of the way below the board
- Tokens written and read, per card and per closed helper
- How much of your 5-hour and weekly limits is used, and when they reset (optional, see below)
- Past chats in a collapsible sidebar
- Light and dark themes

![The dashboard in dark mode](docs/dashboard-dark.png)

![The dashboard in light mode](docs/dashboard-light.png)

*The screenshots show made-up demo data.*

It reads the transcript files Claude Code writes on your computer (`~/.claude/projects`). It only reads them, calls no AI, sends nothing anywhere, and needs only the Python standard library. This is an unofficial tool, not made by Anthropic, and the transcript format it relies on can change.

## Run

```
python dashboard.py
```

Open http://localhost:8791. A different port and a session id can be given: `python dashboard.py 8800 <session-id>`.

On Windows, `start.ps1` runs it in the background on port 8791 and `stop.ps1` stops it.

## Which project it shows

1. The folder named in the `AGENTS_DASHBOARD_PROJECT` environment variable, if set.
2. Otherwise the folder that contains this one, so you can clone it inside your project.
3. Otherwise the project you used most recently.

It follows the newest session at the time it starts. Restart it to follow a newer one.

## Settings

Copy `agents.example.json` to `agents.json` and edit it. `agents.json` is not tracked by git.

- `generic`: the milestones used to estimate a helper's progress
- `agents`: milestones for particular helpers, by name
- `accepted`: helpers to treat as checked
- `checks`: files that should not be empty, listed under "Waiting on you" when they are

## 5-hour and weekly limits

The transcripts do not hold these, so a small Claude Code mod, `limits-mod`, saves them. It needs a Pro or Max plan. From a clone of this repo:

```
claude plugin marketplace add ./
claude plugin install dashboard-limits@agents-dashboard
```

In the desktop app: + next to the prompt box, then Plugins, Add marketplace with this repository, then Add plugin.

Each time a session gets a reply, the mod writes the two percentages and reset times to `~/.claude/agents-dashboard-limits.json`, and nothing else. It makes no requests and uses no tokens. Sessions already open need a restart to load it. Without the mod, the limits are left out.

## Privacy

The server listens on `127.0.0.1` only. The page shows chat titles and summaries of your work, and hides things that look like secrets on a best-effort basis, so check before you share a screenshot.

## Licence

MIT
