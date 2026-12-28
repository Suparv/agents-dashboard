"""Local live view of one Claude Code session and its subagents, with a history of past chats.

Reads the transcript files Claude Code writes to disk (read-only). Calls no AI, standard library only.
Run: python dashboard.py      Open: http://localhost:8791
"""
import datetime
import json
import os
import pathlib
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8791
HERE = pathlib.Path(__file__).resolve().parent
PROJECTS = pathlib.Path.home() / ".claude" / "projects"
LIMITS = pathlib.Path.home() / ".claude" / "agents-dashboard-limits.json"


def project_folder():
    """AGENTS_DASHBOARD_PROJECT, else the folder this one sits in, else the project used most recently."""
    chosen = os.environ.get("AGENTS_DASHBOARD_PROJECT")
    for folder in [chosen] if chosen else [HERE.parent]:
        # Claude Code names a project's transcript folder after its path, with other characters as "-".
        transcripts = PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", str(pathlib.Path(folder).resolve()))
        if any(transcripts.glob("*.jsonl")):
            return transcripts
    if chosen:
        sys.exit(f"No Claude Code chats found for {chosen}")
    newest = max(PROJECTS.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime, default=None)
    if not newest:
        sys.exit(f"No Claude Code chats found in {PROJECTS}")
    return newest.parent


PROJECT = project_folder()
# The newest session when the dashboard starts; pass a session id as the second argument to pin one.
SESSION = sys.argv[2] if len(sys.argv) > 2 else max(PROJECT.glob("*.jsonl"), key=lambda p: p.stat().st_mtime).stem
MAIN_LOG = PROJECT / (SESSION + ".jsonl")
AGENT_LOGS = PROJECT / SESSION / "subagents"
QUIET_AFTER_S = 180
BUSY = ("working", "quiet", "sent_back")
CURRENT_RESULTS = {"finished": "Done, not checked yet", "accepted": "Done", "failed": "Failed"}
SHELLS = ("Bash", "PowerShell")
NOTICE = "<task-notification>"
# Text matches on an ended agent's report; the page labels these "May need you".
NEEDS_OWNER = re.compile(
    r"(?i)\b(need(s|ed)? (the )?owner to|blocked on (the )?owner|waiting (on|for) (the )?owner|"
    r"(cannot|can't|could not) (continue|proceed|finish) without (the owner|your)|"
    r"stopped (for|because|until|to ask)[^.\n]{0,60}(owner|decision|credential|password))")
OPEN_FOR_OWNER = re.compile(r"(?i)open (points? )?for the owner|for the owner to (decide|check)|needs? (your|the owner's) decision")


def seconds_of(timestamp):
    try:
        return datetime.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


SECRETS = (
    (re.compile(r"https?://\S+"), "a link"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "an email address"),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_ -]?key|otp|verification code|one-time code)\b(\s*(?:is|was|[:=])\s*|\s+(?=\S*\d))\S+"), r"\1 (hidden)"),
    (re.compile(r"\beyJ[\w.-]+"), "(hidden)"),
    (re.compile(r"\b(?=[A-Za-z0-9+_=-]*\d)(?=[A-Za-z0-9+_=-]*[A-Za-z])[A-Za-z0-9+_=-]{20,}"), "(hidden)"),
)


def clean(text, limit):
    text = re.sub(r"[*`#>|]+", "", str(text or ""))
    for pattern, replacement in SECRETS:
        text = pattern.sub(replacement, text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def file_name(path):
    return pathlib.PureWindowsPath(str(path)).name


def git_paths(command, output):
    """Changed files that a `git status` or `git diff` the agent ran printed."""
    if not re.search(r"\bgit\b[^\n;&|]*\b(status|diff)\b", command):
        return []
    found = []
    for pattern in (r"^[ ]?[MADRU?]{1,2}[ \t]+(FILE)\s*$", r"^\s*(?:modified|new file):\s+(FILE)\s*$",
                    r"^diff --git a/(FILE) ", r"^\s*(FILE)\s+\|\s+\d+"):
        found += re.findall(pattern.replace("FILE", FILE_PATH), output, re.M)
    return found


def without_heredocs(command):
    """File bodies written through the shell are content, not actions."""
    return re.sub(r"<<-?\s*['\"]?(\w+)['\"]?([^\n]*)\n.*?\n\1\b", r"\2", command, flags=re.S)


FILE_PATH = r"[\w$~{}./\\:\[\]-]*\w\.(?:java|kt|ts|tsx|js|mjs|cjs|py|sql|ya?ml|json|md|xml|ps1|sh|cmd|bat|conf|properties|html|css|toml|env)\b"


def files_written(command):
    """Files a shell command changes: redirect targets, sed -i arguments, and paths in an editing script."""
    command = command.replace("\\", "/")
    bare = without_heredocs(command)
    found = re.findall(r"(?:>|\btee)\s*[\"']?(" + FILE_PATH + ")", bare)
    found += re.findall(r"(?:Set-Content|Out-File)\s+(?:-\w+\s+)?[\"']?(" + FILE_PATH + ")", bare)
    for segment in re.findall(r"\bsed -i[^\n;&|]*(?:'[^']*'|\"[^\"]*\")([^\n;&|]*)", bare):
        found += re.findall(FILE_PATH, segment)
    for body in re.findall(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n(.*?)\n\1\b", command, re.S):
        if re.search(r"write_text\(|\.write\(|open\([^)]*['\"]w", body[1]):
            found += re.findall(r"['\"](" + FILE_PATH + r")['\"]", body[1])
    folders = re.findall(r"(?:^|[;&|]\s*|\n)\s*cd\s+[\"']?([^\s\"';&|]+)", bare)
    folder = folders[0] + "/" if folders else ""
    paths = []
    for path in found:
        if re.search(r"(?i)(^|/)(tmp|temp)/|\$\{?TEMP|scratchpad", path):
            continue
        if file_name(path).startswith(".") and file_name(path).count(".") > 1:
            continue
        paths.append(path if re.match(r"(/|\w:)", path) else folder + path)
    return list(dict.fromkeys(paths))


COMMANDS = (
    (r"\bmvnw?(\.cmd)?\b.*\b(verify|test|install|package)\b", "Running the tests"),
    (r"\bmvnw?(\.cmd)?\b", "Building the Java code"),
    (r"\b(tsc|typecheck)\b", "Checking the types"),
    (r"\b(npm|pnpm|yarn) (run )?build\b|\bnext build\b", "Building the web app"),
    (r"\b(pytest|npm (run )?test)\b", "Running the tests"),
    (r"\bdocker[ -]compose\b|\bdocker\b", "Working with Docker"),
    (r"\bcloudflared\b", "Setting up a public link"),
    (r"\bgit (commit|push)\b", "Saving work in git"),
    (r"\bgit (worktree|checkout|switch|branch|clone|fetch|pull)\b", "Setting up the code in git"),
    (r"\bgit (diff|status|log|show)\b", "Looking over the changes"),
    (r"\b(curl|Invoke-RestMethod|Invoke-WebRequest)\b", "Calling the running service"),
    (r"\b(psql|pg_isready)\b", "Working with the database"),
    (r"\b(npm|pnpm|yarn) (run )?(dev|start)\b", "Starting the web app"),
    (r"\b(npm|pnpm|yarn) (ci|install)\b|\bpip install\b", "Installing packages"),
)


def describe(name, tool_input):
    """Plain words and file names only, never the command or content itself."""
    short = name.split("__")[-1]
    if short == "AskUserQuestion":
        return "Asking you a question"
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if path:
        verb = {"Read": "Reading", "Edit": "Editing", "Write": "Writing"}.get(short, "Using")
        return f"{verb} {file_name(path)}"
    if name in SHELLS:
        command = without_heredocs(str(tool_input.get("command") or ""))
        for pattern, words in COMMANDS:
            if re.search(pattern, command):
                return words
        written = files_written(str(tool_input.get("command") or ""))
        if written:
            more = f" and {len(written) - 1} more" if len(written) > 1 else ""
            return f"Editing {file_name(written[0])}{more}"
        return clean(tool_input.get("description"), 90) or "Running a command"
    if "Claude_Browser" in name or "claude-in-chrome" in name:
        return "Checking a page in the browser"
    if short in ("Grep", "Glob"):
        return "Searching the code"
    if short == "Agent":
        return "Starting a helper: " + clean(tool_input.get("description"), 60)
    if short == "SendMessage":
        return "Sending a message to a helper"
    if short == "update_plan":
        return "Updating the plan"
    if short == "ToolSearch":
        return "Loading a tool"
    return "Using " + short.replace("_", " ")


class Log:
    """One transcript, read incrementally by byte offset."""

    def __init__(self, path):
        self.path = path
        self.reset()

    def reset(self):
        self.offset = 0
        self.first_at = self.last_at = None
        self.model = self.brief = self.last_text = ""
        self.ended = False
        self.calls, self.open, self.tokens, self.read = {}, {}, {}, {}
        self.notices, self.messages, self.stopped = {}, [], {}
        self.plan, self.review_steps, self.passes = [], {}, []
        self.past_plans = []

    def refresh(self):
        size = self.path.stat().st_size
        if size < self.offset:
            self.reset()
        if size == self.offset:
            return
        with self.path.open("rb") as log:
            log.seek(self.offset)
            for line in log:
                if not line.endswith(b"\n"):
                    break
                self.offset += len(line)
                try:
                    self.take(json.loads(line))
                except (ValueError, AttributeError, TypeError, KeyError, IndexError):
                    continue

    def take(self, row):
        kind, at = row.get("type"), seconds_of(row.get("timestamp"))
        if kind == "queue-operation":
            return self.take_notice(row.get("content"), at)
        if kind == "attachment":
            return self.take_notice((row.get("attachment") or {}).get("prompt"), at)
        if kind not in ("user", "assistant"):
            return
        if at:
            self.first_at, self.last_at = self.first_at or at, at
        message = row["message"]
        content = message.get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
        if kind == "user":
            self.ended = False
            self.take_foreground_finish(row.get("toolUseResult"), at)
            for block in blocks:
                if block.get("type") == "tool_result":
                    self.finish_call(block)
                elif block.get("type") == "text":
                    self.brief = self.brief or block["text"][:2000]
                    self.take_notice(block["text"], at)
            return
        if message.get("model") != "<synthetic>":
            self.model = message.get("model") or self.model
        usage = message.get("usage") or {}
        # One message can span several rows with the same id, so keep one count for each.
        self.tokens[message.get("id")] = (at or 0, usage.get("output_tokens") or 0)
        self.read[message.get("id")] = sum(usage.get(key) or 0 for key in
                                           ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        self.ended = message.get("stop_reason") == "end_turn"
        for block in blocks:
            if block.get("type") == "text" and block["text"].strip():
                self.last_text = block["text"][:1500]
            elif block.get("type") == "tool_use" and block["id"] not in self.calls:
                self.start_call(block, at)

    def take_notice(self, text, at):
        if not isinstance(text, str) or not text.startswith(NOTICE):
            return
        def part(tag):
            found = re.search(rf"<{tag}>(.*?)</{tag}>", text, re.S)
            return found.group(1) if found else ""
        key = (part("task-id"), part("status"), part("result")[:2000])
        if key not in self.notices:
            self.notices[key] = at or self.last_at or 0

    def take_foreground_finish(self, result, at):
        """A helper run in the foreground gets no notice: the result of the call that started it is its finish."""
        if isinstance(result, dict) and result.get("status") == "completed" and result.get("agentId"):
            text = "\n".join(part.get("text", "") for part in result.get("content") or [] if isinstance(part, dict))
            self.notices.setdefault((result["agentId"], "completed", text[:2000]), at or 0)

    def start_call(self, block, at):
        name, tool_input = block["name"], block.get("input") or {}
        call = {
            "name": name, "at": at or 0, "done": False, "failed": False, "output": "",
            "path": str(tool_input.get("file_path") or tool_input.get("path") or "").replace("\\", "/"),
            "command": without_heredocs(str(tool_input.get("command") or ""))[:4000],
            "words": describe(name, tool_input),
            "note": clean(tool_input.get("description"), 90), "seen": [],
        }
        if name in ("Edit", "Write"):
            call["wrote"] = [call["path"]]
        else:
            call["wrote"] = files_written(str(tool_input.get("command") or "")) if name in SHELLS else []
        if name == "AskUserQuestion":
            questions = tool_input.get("questions") or [{}]
            call["question"] = clean(questions[0].get("question"), 200)
        self.calls[block["id"]] = self.open[block["id"]] = call
        if name.endswith("update_plan"):
            self.take_plan(tool_input, at)
        elif name == "SendMessage":
            self.messages.append((str(tool_input.get("to") or ""), at or 0))
        elif name == "TaskStop":
            self.stopped[str(tool_input.get("task_id") or "")] = at or 0

    def finish_call(self, block):
        call = self.open.pop(block.get("tool_use_id"), None)
        if not call:
            return
        call["done"], call["failed"] = True, bool(block.get("is_error"))
        if call["name"] in SHELLS:
            content = block.get("content")
            if isinstance(content, list):
                content = "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
            call["output"] = str(content or "")[-4000:]
            call["seen"] = git_paths(call["command"], str(content or "")[:20000])  # task evidence only, not edits

    def take_plan(self, change, at):
        before = {item["text"]: item.get("at") for item in self.plan if item["status"] == "completed"}

        def set_status(number, status):
            if 0 < int(number) <= len(self.plan):
                self.plan[int(number) - 1]["status"] = status
        if change.get("items"):
            listed = {item["content"] for item in change["items"]}
            # A new list replaces the old one. Keep the old one if it holds finished work the new one leaves out.
            if any(item["status"] == "completed" and item["text"] not in listed for item in self.plan):
                self.past_plans.append({"at": at, "steps": self.plan})
            self.plan = [{"text": item["content"], "status": item.get("status", "pending")} for item in change["items"]]
        else:
            current = next((i for i, item in enumerate(self.plan) if item["status"] == "in_progress"), None)
            for number in change.get("done") or []:
                set_status(number, "completed")
            if change.get("advance") and current is not None:
                self.plan[current]["status"] = "completed"
                following = next((i for i, item in enumerate(self.plan) if item["status"] == "pending"), None)
                if following is not None:
                    self.plan[following]["status"] = "in_progress"
            start = change.get("start")
            for number in start if isinstance(start, list) else [start] if start else []:
                set_status(number, "in_progress")
        for item in self.plan:
            item["at"] = (before.get(item["text"]) or at) if item["status"] == "completed" else None
        self.take_reviews(at)

    def take_reviews(self, at):
        """Remember every time a review step is passed, so that a later plan cannot take it back."""
        steps = {}
        for index, item in enumerate(self.plan):
            if "review" not in item["text"].lower():
                continue
            done = item["status"] == "completed"
            moved_on = any(other["status"] != "pending" for other in self.plan[index + 1:])
            before = self.review_steps.get(item["text"])
            if done and not (before and before[0]) or moved_on and before and not any(before):
                self.passes.append(at or 0)
            steps[item["text"]] = (done, moved_on)
        self.review_steps = steps


CHECKS = (("tests", r"\bmvnw?(\.cmd)?\b.*\b(verify|test|install|package)\b|\bpytest\b|\bnpm (run )?test\b", "Ran the tests"),
          ("types", r"\b(tsc|typecheck)\b", "Checked the types"),
          ("build", r"\b(npm|pnpm|yarn) (run )?build\b|\bnext build\b|\bmvnw?(\.cmd)?\b", "Built the code"))
DEEDS = ((r"\bdocker\b", "Worked with Docker"), (r"\bcloudflared\b", "Set up a public link"),
         (r"\bgit (commit|push)\b", "Saved work in git"), (r"\bgit (worktree|checkout|switch|clone|fetch|pull|restore)\b", "Set up the code in git"),
         (r"\b(curl|Invoke-RestMethod|Invoke-WebRequest)\b", "Called the running service"), (r"\b(psql|pg_isready)\b", "Worked with the database"),
         (r"\b(npm|pnpm|yarn) (run )?(dev|start)\b", "Started the web app"), (r"\b(npm|pnpm|yarn) (ci|install)\b|\bpip install\b", "Installed packages"))
READING = r"^\s*(cd [^\n;&|]+(&&|;)\s*)?(cat|sed -n|grep|rg|ls|head|tail|find|wc|git (-C \S+ )?(diff|status|log|show)|Get-Content|Get-ChildItem|Select-String)\b"
FAILURES = r"BUILD FAILURE|Failed to compile|error TS\d|\b[1-9]\d* failed|Failures: [1-9]|Errors: [1-9]"


def outcome(kind, label, call):
    output = call["output"]
    if re.search(r"(?i)running in (the )?background", output[:300]):
        return label.replace("Ran", "Started").replace("Checked", "Started checking").replace("Built", "Started building")
    counts = re.findall(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+)", output)
    tally = f" ({counts[-1][0]} run, {int(counts[-1][1]) + int(counts[-1][2])} failed)" if counts else ""
    if call["failed"] or re.search(FAILURES, output):
        return f"{label}: failed{tally}"
    if kind == "tests" and "mvn" in call["command"] and "BUILD SUCCESS" not in output:
        return label + tally
    return f"{label}: passed{tally}"


def deeds(call):
    """What a finished call achieved, as (kind, detail) pairs; noise gives nothing."""
    name, short = call["name"], call["name"].split("__")[-1]
    edits = [("edit", call["wrote"])] if call["wrote"] and not call["failed"] else []
    if name in ("Edit", "Write"):
        return edits
    if name == "Read":
        return [("read", file_name(call["path"]))]
    if short in ("Grep", "Glob"):
        return [("read", "search " + str(call["at"]))]
    if name in SHELLS:
        command = call["command"]
        for kind, pattern, label in CHECKS:
            if re.search(pattern, command):
                return edits + [("check", outcome(kind, label, call))]
        if edits:
            return edits
        if re.search(READING, command):
            return [("read", "look " + str(call["at"]))]
        for pattern, label in DEEDS:
            if re.search(pattern, command):
                return [("other", label)]
        return [("other", call["note"])] if call["note"] else []
    if "Claude_Browser" in name or "claude-in-chrome" in name:
        return [("other", "Checked a page in the browser")]
    words = {"Agent": "Started a helper: " + call["note"], "SendMessage": "Sent a message to a helper",
             "AskUserQuestion": "Asked you a question", "update_plan": "Updated the plan", "TaskStop": "Stopped a helper"}
    return [("other", words[short])] if short in words else []


def timeline(calls, task_of):
    """Oldest first, with neighbouring reads, edits and repeats merged."""
    entries = []
    for call in calls:
        if not call["done"]:
            continue
        task = task_of(call)
        for kind, detail in deeds(call):
            last = entries[-1] if entries else None
            if not (last and last["kind"] == kind and last["task"] == task and (kind in ("read", "edit") or last["detail"] == detail)):
                last = {"kind": kind, "task": task, "detail": detail, "items": {}, "count": 0}
                entries.append(last)
            last["at"], last["count"] = call["at"], last["count"] + 1
            if kind == "read":
                last["items"][detail] = True
            elif kind == "edit":
                last["items"].update(dict.fromkeys(map(file_name, detail), True))
    for entry in entries:
        names = list(entry.pop("items"))
        kind, detail, count = entry.pop("kind"), entry.pop("detail"), entry.pop("count")
        if kind == "read":
            real = [n for n in names if not n.startswith(("look ", "search "))]
            if len(names) == 1:
                entry["text"] = f"Read {real[0]}" if real else "Looked through the code"
            else:
                entry["text"] = f"Read {len(names)} files" if len(real) == len(names) else f"Looked through the code ({len(names)} looks)"
        elif kind == "edit":
            if len(names) > 1:
                entry["text"] = f"Edited {len(names)} files, including {names[0]}"
            else:
                entry["text"] = f"Edited {names[0]}" + (f" ({count} times)" if count > 1 else "")
        else:
            entry["text"] = detail + (f" ({count} times)" if count > 1 else "")
    return entries


def files_changed(calls):
    counts = {}
    for call in calls:
        if call["done"] and not call["failed"]:
            for name in {file_name(path) for path in call["wrote"]}:
                counts[name] = counts.get(name, 0) + 1
    return [{"name": name, "edits": edits} for name, edits in counts.items()]


def readable(report):
    lines, fenced = [], False
    for line in report.splitlines():
        bare = line.strip()
        if bare.startswith("```"):
            fenced = not fenced
            continue
        if fenced or not bare or re.fullmatch(r"[|:\- ]+", bare):
            continue
        kind = "h" if re.match(r"#+ |\*\*[^*]+\*\*:?$", bare) else "li" if re.match(r"([-*]|\d+\.) ", bare) else "p"
        if bare.startswith("|"):
            bare, kind = " · ".join(cell.strip() for cell in bare.strip("|").split("|")), "li"
        lines.append({"k": kind, "t": clean(re.sub(r"^([-*]|\d+\.) ", "", bare), 900)})
    return lines


logs, lock, best_percent = {}, threading.Lock(), {}
config_seen = {"mtime": None, "data": {}}


def config():
    path = HERE / "agents.json"
    if not path.is_file():
        path = HERE / "agents.example.json"
    try:
        mtime = path.stat().st_mtime
        if mtime != config_seen["mtime"]:
            config_seen.update(data=json.loads(path.read_text(encoding="utf-8")), mtime=mtime)
    except (OSError, ValueError):
        pass  # keep the last good copy while the file is being edited
    return config_seen["data"]


def matches(rule, call):
    for key, field in (("tool", "name"), ("path", "path"), ("command", "command")):
        if key in rule and not re.search(rule[key], call[field], re.I):
            return False
    if "wrote" in rule and not any(re.search(rule["wrote"], "/" + path, re.I) for path in call["wrote"] + call["seen"]):
        return False
    if rule.get("ok") or "output" in rule:
        if not call["done"] or call["failed"]:
            return False
    if "output" in rule and not re.search(rule["output"], call["output"]):
        return False
    return not ("not_output" in rule and re.search(rule["not_output"], call["output"]))


def token_counts(log, after=0, until=float("inf")):
    """Tokens the model wrote and read (cached reads included) in the messages of a time span."""
    ids = [key for key, (at, _) in log.tokens.items() if after <= at < until]
    return {"written": sum(log.tokens[key][1] for key in ids), "read": sum(log.read[key] for key in ids)}


def agent_entry(log, meta, main, now):
    agent_id = log.path.stem.removeprefix("agent-")
    name = meta.get("description") or "Unnamed helper"
    settings = config()
    known = settings.get("agents", {}).get(name, {})
    notices = sorted((at, status) for (task, status, _), at in main.notices.items() if task == agent_id)
    result = next((text for (task, _, text), at in main.notices.items()
                   if task == agent_id and notices and at == notices[-1][0]), "")
    finished_at, status = notices[-1] if notices else (None, "")
    launch = main.calls.get(meta.get("toolUseId"), {})
    stopped_at = main.stopped.get(agent_id)
    sent_at = max((at for to, at in main.messages if to in (agent_id, name)), default=0)
    calls = list(log.calls.values())
    last_at = log.last_at or now
    idle = now - last_at
    running = next((call for call in reversed(list(log.open.values()))), None)

    if launch.get("failed") or (stopped_at and stopped_at > (finished_at or 0) and stopped_at >= last_at - 5):
        state = "failed"
    elif finished_at and (sent_at > finished_at or sent_at and last_at > finished_at + 30):
        # A finished agent only starts again because it was sent a message, even one queued before it finished.
        state = "sent_back"
    elif finished_at and status != "completed":
        state = "failed"
    elif finished_at and last_at <= finished_at + 30:
        state = "finished"
    else:
        state = "quiet" if idle > QUIET_AFTER_S and not running else "working"

    # Reviewed: a review was passed after its last finish, or agents.json lists it as accepted.
    ended_at = max(finished_at or 0, stopped_at or 0) or last_at
    reviewed = any(at > ended_at for at in main.passes) or name in settings.get("accepted", [])
    if state == "finished" and reviewed:
        state = "accepted"

    milestones = known.get("milestones") or settings.get("generic", [])
    done = state in ("finished", "accepted")
    # Work after a completion is a new round: its progress counts only the actions since then.
    again = bool(finished_at) and state in ("working", "quiet", "sent_back")
    since = (sent_at if sent_at > finished_at else finished_at) if again else 0
    counted = [call for call in calls if call["at"] >= since]
    tasks = []
    for milestone in milestones:
        times = [call["at"] for call in counted if any(matches(rule, call) for rule in milestone.get("match", []))]
        needed = milestone.get("min", 1)
        hit, at = len(times) >= needed, None
        if hit:
            at = times[needed - 1]
        if milestone.get("report") and finished_at and status == "completed" and not again:
            hit, at = True, finished_at
        tasks.append({"name": milestone["name"], "done": hit, "at": at, "doing": False, "unseen": False})
    # A finished later task proves the ones it depends on.
    by_name = {task["name"]: task for task in tasks}
    for milestone in reversed(milestones):
        if by_name[milestone["name"]]["done"]:
            for needed in milestone.get("needs", []):
                if needed in by_name:
                    by_name[needed]["done"] = True

    def task_of(call):
        # Later tasks are the more specific ones; "Read the code" matches nearly any command.
        for milestone in reversed(milestones):
            for rule in milestone.get("match", []):
                loose = {key: value for key, value in rule.items() if key not in ("ok", "output", "not_output")}
                if loose and matches(loose, call):
                    return milestone["name"]
        return "Other steps"

    got = total = 0
    for milestone, task in zip(milestones, tasks):
        weight = milestone.get("weight", 1)
        total += weight
        got += weight * task["done"]
        task["unseen"] = done and not task["done"]
    complete = bool(finished_at) and status == "completed" and not again
    percent = 100 if complete else min(95, round(100 * got / total)) if total else 0
    percent = best_percent[agent_id, since] = max(percent, best_percent.get((agent_id, since), 0))

    doing = None
    if not done and state != "failed":
        if running:
            current = task_of(running)
            task = by_name.get(current)
            if task and not task["done"]:
                task["doing"] = True
            doing = {"text": running["words"], "since": running["at"], "task": current if task and task["doing"] else None}
        else:
            doing = {"text": "Thinking about the next step" if calls else "Reading its instructions",
                     "since": calls[-1]["at"] if calls else log.first_at, "task": None}
        if again:
            doing["text"] = "Working on changes: " + doing["text"]

    target = known.get("target") or re.split(r"(?<=[.!?])\s", clean(log.brief, 300))[0]
    ended = done or state == "failed"
    final = (result or log.last_text) if ended else ""
    cleared = state == "failed" and reviewed
    needs = NEEDS_OWNER.search(final) if state != "accepted" and not cleared else None
    report = result or (log.last_text if finished_at else "")
    history = timeline(calls, task_of)
    return {
        "id": agent_id, "name": name, "target": clean(target, 140), "model": log.model or meta.get("model", ""),
        "state": state, "again": again, "percent": percent, "doing": doing, "tasks": tasks,
        "activity": history, "files": files_changed(calls),
        "checks": [e for e in history if re.match("(Ran|Checked|Built|Started (the tests|checking|building))", e["text"])],
        "report": readable(report),
        "startedAt": log.first_at, "endedAt": finished_at if done or state == "failed" else None,
        "lastAt": log.last_at, "actions": len(calls), "tokens": token_counts(log),
        "needsYou": clean(final[final.rfind("\n", 0, needs.start()) + 1:].split("\n")[0], 220) if needs else "",
        "openPoints": bool(not needs and state != "accepted" and OPEN_FOR_OWNER.search(final)),
        "cleared": cleared,
    }


def main_entry(main, agents):
    running = [call for call in main.open.values() if call["name"] != "Agent"]
    calls = list(main.calls.values())
    busy = sum(agent["state"] in BUSY for agent in agents)
    current = next((item for item in main.plan if item["status"] == "in_progress"), None)
    tasks = [{"name": clean(item["text"], 90), "done": item["status"] == "completed", "at": item.get("at"),
              "doing": item is current, "unseen": False} for item in main.plan]
    if running:
        text, since = running[-1]["words"], running[-1]["at"]
    elif main.ended:
        text = f"Waiting for {busy} helper{'s' if busy != 1 else ''} to finish" if busy else "Waiting for you"
        since = main.last_at
    else:
        text, since = "Thinking about the next step", calls[-1]["at"] if calls else main.first_at
    finished = sum(task["done"] for task in tasks)
    plans = [{"at": plan["at"], "steps": [{"name": clean(item["text"], 90), "done": item["status"] == "completed",
                                           "at": item.get("at"), "doing": False, "unseen": False, "left": item["status"] != "completed"}
                                          for item in plan["steps"]]} for plan in main.past_plans]
    # A plan's tokens are those of the main session since the plan before it was replaced.
    for index, plan in enumerate(plans):
        plan["tokens"] = token_counts(main, plans[index - 1]["at"] if index else 0, plan["at"])
    every_step = [step for plan in plans for step in plan["steps"]] + tasks

    def step_at(call):
        later = [task for task in every_step if task["done"] and task["at"] and task["at"] >= call["at"]]
        return min(later, key=lambda task: task["at"])["name"] if later else clean(current["text"], 90) if current else "Other steps"

    history = timeline(calls, step_at)
    history += [{"task": "Helpers", "at": at, "text": "A helper finished: " + names.get(task, "helper")}
                for names in [{agent["id"]: agent["name"] for agent in agents}]
                for (task, status, _), at in main.notices.items() if task in names]
    history.sort(key=lambda entry: entry["at"])
    return {
        "doing": {"text": text, "since": since, "task": clean(current["text"], 90) if current else None},
        "lastAt": main.last_at, "model": main.model, "tokens": token_counts(main), "startedAt": main.first_at,
        "actions": len(calls), "tasks": tasks, "activity": history, "files": files_changed(calls), "checks": [],
        "report": [], "percent": round(100 * finished / len(tasks)) if tasks else None, "plans": plans,
    }


def waiting_on_you(main, agents):
    """Only three local facts count: a configured check, an unanswered question, an ended agent's report."""
    items = []
    for check in config().get("checks", []):
        if check.get("kind") != "file_empty":
            continue
        try:
            empty = pathlib.Path(check["path"]).stat().st_size == 0  # size only, never the content
        except FileNotFoundError:
            empty = True
        except (OSError, KeyError):
            continue
        if empty:
            items.append({"id": "check:" + check["path"], "title": check.get("title", ""), "how": check.get("how", ""),
                          "where": check["path"], "blocks": check.get("blocks", ""), "agent": None, "sure": True})
    for key, call in main.open.items():
        if call["name"] == "AskUserQuestion":
            items.append({"id": key, "title": "The main session asked you a question", "how": call.get("question", ""),
                          "where": "Claude chat", "blocks": "The main session is waiting for the answer.",
                          "agent": "main", "sure": True})
    for agent in agents:
        if agent["needsYou"]:
            items.append({"id": "agent:" + agent["id"], "title": "May need you: " + agent["name"], "how": agent["needsYou"],
                          "where": "Its final report (text match)", "blocks": "Its task has ended; check before relying on it.",
                          "agent": agent["id"], "sure": False})
    return items


last_limits = None


def plan_limits():
    """The 5-hour and weekly limits as limits-mod last saved them, or None when it is not in use."""
    global last_limits
    try:
        saved = json.loads(LIMITS.read_text(encoding="utf-8"))
        last_limits = {"at": seconds_of(saved["at"]),
                       "windows": [{"kind": window["kind"], "percent": window["percentUsed"],
                                    "resetsAt": seconds_of(window.get("resetsAt"))} for window in saved["limits"]]}
    except FileNotFoundError:
        last_limits = None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass  # caught halfway through a write: keep the reading before it
    return last_limits


def page_version():
    return f"{(HERE / 'index.html').stat().st_mtime_ns}-{pathlib.Path(__file__).stat().st_mtime_ns}"


def helpers_of(paths, main, now, cache):
    """The helpers of one chat, in the order they started."""
    agents = []
    for path in paths:
        try:
            log = cache.setdefault(path, Log(path))
            log.refresh()
            try:
                meta = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {}
            agents.append(agent_entry(log, meta, main, now))
        except OSError:
            continue
    agents.sort(key=lambda agent: (agent["startedAt"] or now, agent["id"]))
    return agents


def place_on_board(agents):
    """The board keeps only helpers that still need attention."""
    for number, agent in enumerate(agents):
        agent["tint"] = number % 8
        cleared = agent.pop("cleared")
        # A failed helper is also settled once a later one takes over under the same name.
        if agent["state"] == "failed" and any(later["name"] == agent["name"] for later in agents[number + 1:]):
            cleared, agent["needsYou"], agent["openPoints"] = True, "", False
        unsettled = agent["state"] in BUSY or agent["state"] == "failed" and not cleared
        agent["onBoard"] = unsettled or bool(agent["needsYou"])


def state():
    with lock:
        now = time.time()
        main = logs.setdefault(MAIN_LOG, Log(MAIN_LOG))
        main.refresh()
        agents = helpers_of(AGENT_LOGS.glob("*.jsonl"), main, now, logs)
        place_on_board(agents)
        return {"at": now, "version": page_version(), "limits": plan_limits(),
                "main": main_entry(main, agents), "agents": agents, "waiting": waiting_on_you(main, agents)}


# History of all chats. It has its own lock and caches, so it never delays or changes the board.
history_lock = threading.Lock()
summaries, past_helpers = {}, {}


def stamp(path):
    status = path.stat()
    return status.st_size, status.st_mtime_ns


def helper_files(session):
    folder = PROJECT / session / "subagents"
    logs_of = (meta.with_name(meta.name.removesuffix(".meta.json") + ".jsonl") for meta in folder.glob("agent-*.meta.json"))
    return [path for path in logs_of if path.is_file()]


def row_of(line):
    try:
        row = json.loads(line)
    except ValueError:
        return {}
    return row if isinstance(row, dict) else {}


def lines_from_end(log):
    position, rest = log.seek(0, 2), b""
    while position:
        step = min(position, 1 << 18)
        position -= step
        log.seek(position)
        rest, *lines = (log.read(step) + rest).split(b"\n")
        yield from reversed(lines)
    yield rest


def opening_words(row):
    """What the user typed, if this row is a real message from them."""
    if row.get("type") != "user" or row.get("isMeta") or row.get("isCompactSummary"):
        return ""
    content = (row.get("message") or {}).get("content")
    blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
    for block in blocks:
        if block.get("type") != "text":
            continue
        text = re.sub(r"</?pasted_content[^>]*>", "", str(block.get("text") or "")).strip()
        if text and not text.startswith(("<", "[Request interrupted", "Caveat:")):
            return text[:2000]
    return ""


def read_summary(path):
    """Title and first and last activity, read from the two ends of the file only."""
    first_at = last_at = None
    title = words = ""
    with path.open("rb") as log:
        for line in log:
            row = row_of(line)
            if row.get("type") in ("user", "assistant"):
                first_at = first_at or seconds_of(row.get("timestamp"))
                words = words or opening_words(row)
            if first_at and words:
                break
        for line in lines_from_end(log):
            if not title and b'"custom-title"' in line:
                row = row_of(line)
                title = row.get("customTitle") if row.get("type") == "custom-title" else ""
            if not last_at and b'"timestamp"' in line:
                row = row_of(line)
                last_at = seconds_of(row.get("timestamp")) if row.get("type") in ("user", "assistant") else None
            if title and last_at:
                break
    return {"id": path.stem, "title": clean(title or words, 90) or "Untitled chat", "firstAt": first_at, "lastAt": last_at}


def history():
    with history_lock:
        chats = []
        for path in PROJECT.glob("*.jsonl"):
            try:
                key = stamp(path)
                if summaries.get(path, (None,))[0] != key:
                    summaries[path] = key, read_summary(path)
            except OSError:
                continue
            chat = summaries[path][1]
            if chat["lastAt"]:
                chats.append({**chat, "helpers": len(helper_files(path.stem)), "current": path.stem == SESSION})
    chats.sort(key=lambda chat: chat["lastAt"], reverse=True)
    return {"chats": chats}


def past_result(agent, now):
    if agent["state"] == "failed":
        return "Failed"
    # Another chat may still be running: believe that only while its helper is still writing.
    if agent["state"] in BUSY and now - (agent["lastAt"] or 0) < QUIET_AFTER_S:
        return "Working"
    finished = agent["state"] in ("finished", "accepted") or agent["again"] and agent["state"] != "sent_back"
    return "Done" if finished else "Ended without a result"


def chat_helpers(session):
    paths, now = helper_files(session), time.time()
    if session == SESSION:
        listed = {path.stem.removeprefix("agent-") for path in paths}
        agents = [agent for agent in state()["agents"] if agent["id"] in listed]
        results = [CURRENT_RESULTS.get(agent["state"], "Working") for agent in agents]
    else:
        with history_lock:
            path = PROJECT / (session + ".jsonl")
            key = [stamp(file) for file in [path, *sorted(paths)]]
            if past_helpers.get(session, (None,))[0] != key:
                main = Log(path)
                main.refresh()
                past_helpers[session] = key, helpers_of(paths, main, now, {})
            agents = past_helpers[session][1]
        results = [past_result(agent, now) for agent in agents]
    return {"helpers": [{"id": agent["id"], "name": clean(agent["name"], 90), "result": result,
                         "startedAt": agent["startedAt"], "endedAt": agent["endedAt"] or (None if result == "Working" else agent["lastAt"]),
                         "report": agent["report"]} for agent, result in zip(agents, results)]}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        # Only this computer's own address, so that no website can read the page through a browser.
        if self.headers.get("Host") not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            return self.send_error(403)
        if self.path == "/api/state":
            return self.answer("application/json", json.dumps(state()).encode())
        if self.path == "/api/history":
            return self.answer("application/json", json.dumps(history()).encode())
        if self.path.startswith("/api/chat/"):
            session = self.path.removeprefix("/api/chat/")
            # A plain id of a file that exists: nothing in the address can point anywhere else.
            if not (re.fullmatch(r"[A-Za-z0-9-]+", session) and (PROJECT / (session + ".jsonl")).is_file()):
                return self.send_error(404)
            return self.answer("application/json", json.dumps(chat_helpers(session)).encode())
        if self.path == "/":
            page = (HERE / "index.html").read_bytes().replace(b"__PAGE_VERSION__", page_version().encode())
            return self.answer("text/html; charset=utf-8", page)
        return self.send_error(404)

    def answer(self, content_type, body):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *arguments):
        pass


class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows reuse would let two servers share the port


if __name__ == "__main__":
    Server(("127.0.0.1", PORT), Handler).serve_forever()
