#!/usr/bin/env python3
"""Claude Code hook that publishes this chat's activity to the ai-agents dashboard.

Claude Code runs this script for each lifecycle hook (see
``claude/settings.json``) with the event as JSON on stdin. It keeps the same
pane options the Copilot ``env-dashboard`` extension writes, so
``terminal/ai-agents.conf`` renders both hosts alike:

    @env-dashboard-owner   this chat's session id (claims the pane)
    @env-dashboard-host    "claude": marks the pane as a Claude Code chat
    @env-copilot-state     READY, WORKING, SUBAGENTS, NEEDS YOU, QUESTION, YOUR TURN, DONE, ERROR
    @env-copilot-since     start of the run, or when the turn finished
    @env-copilot-took      length of the finished turn, in seconds
    @env-claude-agents     ids of this chat's running subagents (space separated)
    @env-claude-resume     the running state to return to after NEEDS YOU
    @env-claude-closing    "1" while the /digits:done recap is being written
    @env-claude-asked      when the current NEEDS YOU prompt was raised

Claude Code sends no hook event when a permission prompt is answered, so the
next event after an approval is the tool's PostToolUse, which a long command
delays for minutes. A detached helper (this script run with
``--watch-approval``) therefore watches the pane once NEEDS YOU is set: when
the dialog it saw is gone and the composer and ``esc to interrupt`` are back,
the prompt was answered and the tool is running, so it restores the running
state.

It also unsets ``@env-chat-title`` (set by the chat with ``digits-title``)
when a brand-new chat starts or the chat is cleared, because either starts a
new task.

After a ``/digits:done`` recap the chat shows DONE, its title and waiting
reason are cleared, and a detached helper (this script run with
``--clear-after-done``) types ``/clear [DONE] <title>`` into the idle pane, so
the finished conversation is kept under that name and the pane is free for the
next task. The fresh conversation gets its environment name back on its first
prompt (``@env-claude-rename``), the only output this script ever prints.

The chat's session id and title are also saved per environment in
``$DIGITS_STATE_DIR/chats/<environment>`` (default
``~/.local/state/digits``) as one line, ``<session id>\\t<title>``, which
``digits-title`` writes too. When that same conversation resumes in a pane
without a title (after a reboot or restart, say), the saved title comes back,
and ``ai-agents --resume`` and ``--restart`` use the saved id to resume the
exact conversation.

Every chat also leaves one Markdown record in the recap ledger
(``$DIGITS_RECAPS_DIR``, default ``~/.local/share/digits/recaps``): the
``/digits:done`` recap when there is one, otherwise a quick note written when
the chat ends. ``/digits:standup-update`` rolls these up.

``transition`` holds every rule and does no I/O; ``main`` reads the pane's
options, applies the transition and writes the changes back. The script never
blocks Claude Code: it always exits 0 and reports problems on stderr.
"""

import calendar
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time

OWNER = "@env-dashboard-owner"
STATE = "@env-copilot-state"
SINCE = "@env-copilot-since"
TOOK = "@env-copilot-took"
AGENTS = "@env-claude-agents"
HOST = "@env-dashboard-host"
RESUME = "@env-claude-resume"
CLOSING = "@env-claude-closing"
ASKED = "@env-claude-asked"
OPTIONS = (OWNER, STATE, SINCE, TOOK, AGENTS, HOST, RESUME, CLOSING, ASKED)
TITLE = "@env-chat-title"  # kept across resume, fork, compaction and SessionEnd
WAITING_REASON = "@env-waiting-reason"
WAITING_OWNER = "@env-waiting-owner"
RENAME = "@env-claude-rename"  # environment name to restore after our /clear
READ_OPTIONS = OPTIONS + (TITLE, RENAME)
HOST_NAME = "claude"
SESSION = "ai-agents"  # only panes of the managed dashboard session are touched

RUNNING = ("WORKING", "SUBAGENTS")
DONE_COMMAND = "/digits:done"
ENVIRONMENTS = (
    "left_pinky", "left_ring", "left_middle", "left_pointer", "left_thumb",
    "right_thumb", "right_pointer", "right_middle", "right_ring", "right_pinky",
)
CLEAR_DELAY = 2  # seconds the helper waits before typing /clear
WATCH_INTERVAL = 1  # seconds between the approval watcher's screen checks
WATCH_LIMIT = 2 * 60 * 60  # the approval watcher gives up after this long
MAX_DONE_NAME = 80
RECAPS_VARIABLE = "DIGITS_RECAPS_DIR"
DEFAULT_RECAPS = "~/.local/share/digits/recaps"
TRANSCRIPT_WINDOW = 512 * 1024  # bytes read from each end of a transcript
MAX_NOTE = 600  # characters kept from the first request and last reply
STATE_VARIABLE = "DIGITS_STATE_DIR"
DEFAULT_STATE = "~/.local/state/digits"
_SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TOOL_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")
INPUT_NOTIFICATIONS = (
    "permission_prompt",
    "elicitation_dialog",
    "elicitation_url_dialog",
    "agent_needs_input",
    "worker_permission_prompt",
)
QUESTION_TOOL = "AskUserQuestion"
WAITING_ON_USER = ("NEEDS YOU", "QUESTION")
TMUX = "tmux"
TMUX_TIMEOUT = 2


def _agents(current):
    return [item for item in current.get(AGENTS, "").split() if item]


def _background_agents(event):
    """True when Stop reports a running background agent task."""
    for task in event.get("background_tasks") or ():
        if isinstance(task, dict) and task.get("status") == "running" and task.get("type") == "agent":
            return True
    return False


def _needs_input(name, event):
    return name == "PermissionRequest" or (
        name == "Notification" and event.get("notification_type") in INPUT_NOTIFICATIONS
    )


def _asks_question(name, event):
    return name == "PreToolUse" and event.get("tool_name") == QUESTION_TOOL


def _finish(current, now, label="YOUR TURN"):
    """Close the run: record how long it took and when it finished."""
    since = current.get(SINCE, "")
    took = str(max(0, now - int(since))) if since.isdigit() else None
    return {STATE: label, SINCE: str(now), TOOK: took}


def transition(current, event, now):
    """Return the option changes for one hook event.

    ``current`` maps option names to their values ("" when unset); ``event`` is
    the hook payload; ``now`` is the current Unix time in whole seconds. The
    result maps option names to new values, with None meaning "unset"; an empty
    dict means nothing changes.
    """
    name = event.get("hook_event_name", "")
    session = str(event.get("session_id") or "")
    owner = current.get(OWNER, "")
    agent_id = str(event.get("agent_id") or "")
    mine = {OWNER: session, HOST: HOST_NAME}

    if name == "SessionStart":
        if agent_id:
            return {}  # a child agent starting never resets the parent's pane
        if event.get("source") == "compact":
            # Compaction can happen mid-turn; only make sure the pane is ours.
            return {} if owner == session and current.get(HOST) == HOST_NAME else mine
        changes = dict(mine, **{
            STATE: "READY", SINCE: None, TOOK: None, AGENTS: None, RESUME: None, CLOSING: None,
            ASKED: None,
        })
        if event.get("source") in ("startup", "clear"):
            changes[TITLE] = None
        return changes
    if owner and owner != session:
        return {}  # another chat owns this pane
    claim = {} if owner and current.get(HOST) == HOST_NAME else mine
    state = current.get(STATE, "")

    if name == "SessionEnd":
        return {option: None for option in OPTIONS} if owner else {}

    asking = _asks_question(name, event)
    if asking or _needs_input(name, event):
        # Checked before the child-agent rule: a subagent waiting for approval
        # needs the user just as much as the main chat does. Remember the
        # running state, so the subagent's next tool event can restore it.
        # The question tool (and any prompt raised while it is open) is a
        # QUESTION; anything else needs an approval.
        question = asking or event.get("tool_name") == QUESTION_TOOL or state == "QUESTION"
        changes = dict(claim, **{
            STATE: "QUESTION" if question else "NEEDS YOU",
            # Stamps this prompt for the approval watcher (see main).
            ASKED: None if question else str(now),
        })
        if state in RUNNING:
            changes[RESUME] = state
        return changes

    if agent_id and state in WAITING_ON_USER and name in TOOL_EVENTS:
        # The subagent's tool ran, so the approval was given.
        return dict(claim, **{STATE: current.get(RESUME) or "WORKING", RESUME: None})

    if agent_id:
        # Child agents never start or finish the parent's turn. Only real
        # subagents (with a type) are counted; Claude Code's own background
        # agents (empty type) run after Stop and must be ignored.
        if not event.get("agent_type"):
            return {}
        agents = _agents(current)
        if name == "SubagentStart" and agent_id not in agents:
            agents.append(agent_id)
        elif name == "SubagentStop" and agent_id in agents:
            agents.remove(agent_id)
        else:
            return {}
        changes = dict(claim, **{AGENTS: " ".join(agents) or None})
        waiting_on_subagents = state == "SUBAGENTS" or (
            state in WAITING_ON_USER and current.get(RESUME) == "SUBAGENTS"
        )
        if not agents and waiting_on_subagents:
            changes.update(_finish(current, now))
            changes[RESUME] = None
        elif agents and state == "YOUR TURN":
            changes[STATE] = "SUBAGENTS"
        return changes

    if name == "UserPromptSubmit":
        # A prompt queued while the chat is mid-turn continues that run; any
        # other prompt (including a subagent's result after Stop, which cannot
        # be told apart from one the user typed) starts a fresh one.
        # /digits:done typed on its own marks the run as the closing recap,
        # so its Stop shows DONE; any other prompt cancels that.
        keep_run = state == "WORKING" and current.get(SINCE, "").isdigit()
        closing = str(event.get("prompt") or "").strip() == DONE_COMMAND
        return dict(claim, **{
            STATE: "WORKING",
            SINCE: current[SINCE] if keep_run else str(now),
            TOOK: None,
            RESUME: None,
            CLOSING: "1" if closing else None,
        })
    if name in TOOL_EVENTS:
        changes = dict(claim)
        if state != "WORKING":
            changes[STATE] = "WORKING"
            changes[RESUME] = None
        if not current.get(SINCE, "").isdigit() or state not in RUNNING + WAITING_ON_USER:
            changes[SINCE] = str(now)
            changes[TOOK] = None
        return changes
    if name == "Notification" and event.get("notification_type") == "idle_prompt":
        # Idle and waiting for input, yet still marked busy: the turn ended
        # without a Stop event (for example, it was interrupted).
        return dict(claim, **_finish(current, now)) if state in RUNNING else {}
    if name == "Stop":
        busy = _background_agents(event) or bool(_agents(current))
        if busy:
            return dict(claim, **{STATE: "SUBAGENTS", RESUME: None, CLOSING: None})
        done = bool(current.get(CLOSING))
        changes = dict(claim, **_finish(current, now, "DONE" if done else "YOUR TURN"))
        changes.update({RESUME: None, CLOSING: None})
        if done:
            # The task is finished: drop its title and any waiting reason.
            changes.update({TITLE: None, WAITING_REASON: None, WAITING_OWNER: None})
        return changes
    if name == "StopFailure":
        return dict(claim, **{STATE: "ERROR", AGENTS: None, RESUME: None, CLOSING: None})
    return {}


def environment_name(cwd, root):
    """The Digits environment (``left-pinky``) holding ``cwd``, or ""."""
    if not cwd or not root:
        return ""
    cwd, root = os.path.realpath(cwd), os.path.realpath(root)
    relative = os.path.relpath(cwd, root)
    first = relative.split(os.sep)[0]
    if relative.startswith(os.pardir) or first not in ENVIRONMENTS:
        return ""
    return first.replace("_", "-")


def done_name(title, environment, now):
    """The name the finished conversation keeps: ``[DONE] <title>``."""
    text = " ".join("".join(c if c.isprintable() else " " for c in str(title or "")).split())
    if not text:
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
        text = " ".join(part for part in (environment, stamp) if part)
    return "[DONE] " + text[:MAX_DONE_NAME].rstrip()


def composer_is_empty(lines):
    """True when the last prompt line (``❯``) holds no typed text.

    ``lines`` is ``capture-pane -e`` output. Claude Code draws its input line
    as ``❯`` plus a space; an empty input shows nothing after it or only dim
    (SGR 2) placeholder text, while typed text is never dim.
    """
    prompts = [line for line in lines if "\u276f" in line]
    if not prompts:
        return False
    rest = prompts[-1].split("\u276f", 1)[1].lstrip(" \u00a0").rstrip()
    return re.fullmatch(r"(?:\x1b\[(?:0|39|22)m)*(?:\x1b\[2m[^\x1b]*(?:\x1b\[(?:0|22)m)?)?", rest) is not None


def rename_output(current, event):
    """Hook stdout restoring the environment name after our /clear, or None."""
    name = current.get(RENAME, "")
    if not name or event.get("hook_event_name") != "UserPromptSubmit" or event.get("session_title"):
        return None
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "sessionTitle": name}}


# --- saved chat state ------------------------------------------------------------


def chat_state_path(environ, environment):
    """The state file of ``environment`` (``left-ring`` or ``left_ring``)."""
    root = os.path.expanduser(environ.get(STATE_VARIABLE) or DEFAULT_STATE)
    return os.path.join(root, "chats", environment.replace("-", "_"))


def read_chat_state(path):
    """The saved ``(session, title)``; ``("", "")`` when missing or invalid."""
    try:
        with open(path, encoding="utf-8") as handle:
            line = handle.readline().rstrip("\n")
    except (OSError, UnicodeDecodeError):
        return "", ""
    session, _, title = line.partition("\t")
    if not _SESSION_ID.fullmatch(session):
        return "", ""
    return session, title


def write_chat_state(path, session, title):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = "{}.{}.tmp".format(path, os.getpid())
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write("{}\t{}\n".format(session, " ".join(str(title or "").split())))
    os.replace(temporary, path)


def restored_title(current, event, changes, saved):
    """The saved title to show again when its conversation resumes, or None.

    Only a main-chat ``SessionStart`` (resume or compact) of the saved session
    id, in a pane that would otherwise show no title, gets it back.
    """
    if event.get("hook_event_name") != "SessionStart" or event.get("agent_id"):
        return None
    if event.get("source") not in ("resume", "compact"):
        return None
    session, title = saved
    if not title or session != str(event.get("session_id") or ""):
        return None
    after = changes[TITLE] if TITLE in changes else current.get(TITLE, "")
    return None if after else title


def state_to_save(current, event, changes, saved):
    """The ``(session, title)`` to save after this event, or None for no write.

    Written for main-chat events while this session owns the pane. SessionEnd
    keeps the record, so the conversation can be resumed later.
    """
    session = str(event.get("session_id") or "")
    if event.get("agent_id") or not _SESSION_ID.fullmatch(session):
        return None
    owner = changes[OWNER] if OWNER in changes else current.get(OWNER, "")
    if owner != session:
        return None
    title = changes[TITLE] if TITLE in changes else current.get(TITLE, "")
    record = (session, " ".join(str(title or "").split()))
    return None if record == saved else record


# --- recap ledger --------------------------------------------------------------


def _text(content):
    """Plain text of a transcript message's content (string or block list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block.get("text", "") for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def _records(data):
    for line in data.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue  # a line cut at the window edge, or not JSON
        if isinstance(record, dict):
            yield record


def transcript_facts(path):
    """Start time, folder, branch, first request and last reply of a transcript.

    Reads at most ``TRANSCRIPT_WINDOW`` bytes from each end, so long chats stay
    fast. Prompts that are system or command wrappers (starting with ``<``)
    are not requests.
    """
    facts = {"started": "", "cwd": "", "branch": "", "first_request": "", "last_reply": ""}
    if not path:
        return facts
    with open(path, "rb") as handle:
        head = handle.read(TRANSCRIPT_WINDOW)
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - TRANSCRIPT_WINDOW))
        tail = handle.read()
    for record in _records(head.decode("utf-8", "replace")):
        facts["started"] = facts["started"] or str(record.get("timestamp") or "")
        if record.get("type") == "user" and not record.get("isSidechain"):
            facts["cwd"] = facts["cwd"] or str(record.get("cwd") or "")
            facts["branch"] = facts["branch"] or str(record.get("gitBranch") or "")
            text = _text((record.get("message") or {}).get("content")).strip()
            if text and not text.startswith("<") and not facts["first_request"]:
                facts["first_request"] = text
    for record in _records(tail.decode("utf-8", "replace")):
        if record.get("type") == "assistant" and not record.get("isSidechain"):
            text = _text((record.get("message") or {}).get("content")).strip()
            if text:
                facts["last_reply"] = text
    return facts


def recaps_root(environ):
    return os.path.expanduser(environ.get(RECAPS_VARIABLE) or DEFAULT_RECAPS)


def _clip(text, limit):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


def ledger_file(root, environment, session, started, now):
    """The session's record, filed under the local date the chat started.

    ``started`` is the transcript's first UTC timestamp; without one the
    current date is used. An existing record from either date is reused.
    """
    name = "{}--{}.md".format(environment or "claude", session)
    dates = []
    if started:
        try:
            utc = calendar.timegm(time.strptime(started[:19], "%Y-%m-%dT%H:%M:%S"))
            dates.append(time.strftime("%Y/%m/%d", time.localtime(utc)))
        except ValueError:
            pass
    dates.append(time.strftime("%Y/%m/%d", time.localtime(now)))
    for date in dates:
        path = os.path.join(root, date, name)
        if os.path.exists(path):
            return path
    return os.path.join(root, dates[0], name)


def _read_kind(path):
    """The ``recap`` field of an existing record ("" when none)."""
    try:
        with open(path, encoding="utf-8") as handle:
            head = handle.read(4096)
    except OSError:
        return ""
    match = re.search(r'^recap: "?([a-z]+)"?$', head, re.M)
    return match.group(1) if match else ""


def write_recap(environ, event, title, kind, body, now):
    """Write the session's ledger record; a quick note never replaces a full recap.

    Returns the path written, or "" when nothing was written.
    """
    session = str(event.get("session_id") or "")
    if not session or any(c in session for c in "/\\"):
        return ""
    facts = transcript_facts(str(event.get("transcript_path") or ""))
    if kind == "quick":
        if not facts["first_request"]:
            return ""  # nothing was asked: no record
        body = "- First request: {}\n- Last reply: {}".format(
            _clip(facts["first_request"], MAX_NOTE), _clip(facts["last_reply"], MAX_NOTE) or "(none)"
        )
    cwd = str(event.get("cwd") or facts["cwd"] or "")
    environment = environment_name(cwd, os.path.expanduser(environ.get("AI_AGENTS_ROOT") or "~"))
    root = recaps_root(environ)
    path = ledger_file(root, environment, session, facts["started"], now)
    if kind == "quick" and _read_kind(path) == "full":
        return ""
    fields = [
        ("host", "claude"),
        ("environment", environment),
        ("session", session),
        ("title", title or ""),
        ("cwd", cwd),
        ("branch", facts["branch"]),
        ("started", facts["started"]),
        ("ended", time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now))),
        ("ended_by", "done" if kind == "full" else str(event.get("reason") or "")),
        ("recap", kind),
        ("transcript", str(event.get("transcript_path") or "")),
    ]
    text = "---\n{}\n---\n\n{}\n".format(
        "\n".join("{}: {}".format(key, json.dumps(value, ensure_ascii=False)) for key, value in fields),
        str(body or "").strip(),
    )
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temporary, path)
    return path


# --- tmux transport ------------------------------------------------------------


def socket_path(value):
    """The socket path from $TMUX ("<path>,<pid>,<session>")."""
    return ",".join(value.split(",")[:-2])


def _tmux(socket, *args):
    result = subprocess.run(
        [TMUX, "-S", socket, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=TMUX_TIMEOUT,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "tmux {} failed".format(args[0]))
    return result.stdout


def read_options(socket, pane):
    """The pane's session name and its dashboard options."""
    separator = "\x1f"
    output = _tmux(
        socket, "display-message", "-p", "-t", pane,
        separator.join(["#{session_name}"] + ["#{%s}" % option for option in READ_OPTIONS]),
    )
    values = output.rstrip("\n").split(separator)
    if len(values) != len(READ_OPTIONS) + 1:
        raise RuntimeError("unexpected tmux reply for pane {}".format(pane))
    return values[0], dict(zip(READ_OPTIONS, values[1:]))


def write_options(socket, pane, changes):
    commands = []
    for option, value in changes.items():
        if commands:
            commands.append(";")
        if value is None:
            commands += ["set-option", "-p", "-u", "-t", pane, option]
        else:
            commands += ["set-option", "-p", "-t", pane, option, value]
    _tmux(socket, *commands)
    # Redraw now rather than at the next one-second tick. With no client
    # attached there is nothing to redraw, and tmux reports an error.
    try:
        _tmux(socket, "refresh-client", "-S")
    except (RuntimeError, subprocess.SubprocessError):
        pass


def _lock_path(socket, pane):
    name = "digits-env-dashboard-{}-{}.lock".format(
        os.getuid(), "".join(c if c.isalnum() else "_" for c in socket + pane)
    )
    return os.path.join(tempfile.gettempdir(), name)


def clear_after_done(socket, pane, session, name, environment, sleep=time.sleep):
    """Type ``/clear <name>`` into the pane if the DONE chat is still idle there.

    Returns True when the command was typed. Nothing is typed if another chat
    owns the pane, the state left DONE, the pane is in copy mode or the user
    has started typing.
    """
    sleep(CLEAR_DELAY)
    info = _tmux(
        socket, "display-message", "-p", "-t", pane,
        "\x1f".join(["#{session_name}", "#{%s}" % OWNER, "#{%s}" % STATE, "#{pane_in_mode}"]),
    ).rstrip("\n").split("\x1f")
    if info != [SESSION, session, "DONE", "0"]:
        return False
    if not composer_is_empty(_tmux(socket, "capture-pane", "-e", "-p", "-t", pane).splitlines()):
        return False
    if environment:
        _tmux(socket, "set-option", "-p", "-t", pane, RENAME, environment)
    _tmux(socket, "send-keys", "-t", pane, "-l", "/clear " + name)
    _tmux(socket, "send-keys", "-t", pane, "Enter")
    return True


_SGR = re.compile(r"\x1b\[[0-9;:?]*m")
_RULE = re.compile(r"\s*─{8,}.*")  # a composer rule; may end in the session name
_PROMPTS = ("❯", "›", ">")


def prompt_answered(screen):
    """True when a ``capture-pane`` screen shows a chat running a tool again.

    A permission dialog replaces Claude Code's composer (the prompt between
    the last two horizontal rules) and its ``esc to interrupt`` footer; both
    are back once the dialog is answered and the tool runs.
    """
    lines = [_SGR.sub("", line) for line in screen.splitlines() if line.strip()]
    if not any("esc to interrupt" in line for line in lines):
        return False
    rules = [i for i, line in enumerate(lines) if _RULE.fullmatch(line)]
    if len(rules) < 2 or rules[-1] - rules[-2] < 2:
        return False
    first = lines[rules[-2] + 1].strip()
    return first.startswith(_PROMPTS)


def watch_approval(socket, pane, session, stamp, sleep=time.sleep, clock=time.monotonic):
    """Restore the running state once the NEEDS YOU prompt stamped ``stamp`` is answered.

    The dialog must have been seen first (the hook can run before it is
    drawn). Gives up, changing nothing, when the pane's owner, state or stamp
    changes, or after ``WATCH_LIMIT`` seconds. Returns True when it restored
    the state.
    """
    fields = ["#{session_name}", "#{%s}" % OWNER, "#{%s}" % STATE, "#{%s}" % ASKED]
    expected = [SESSION, session, "NEEDS YOU", stamp]

    def still_waiting():
        info = _tmux(socket, "display-message", "-p", "-t", pane, "\x1f".join(fields))
        return info.rstrip("\n").split("\x1f") == expected

    deadline = clock() + WATCH_LIMIT
    seen_dialog = False
    while clock() < deadline:
        if not still_waiting():
            return False
        answered = prompt_answered(_tmux(socket, "capture-pane", "-e", "-p", "-t", pane))
        if not answered:
            seen_dialog = True
        elif seen_dialog:
            with open(_lock_path(socket, pane), "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if not still_waiting():
                    return False
                _, current = read_options(socket, pane)
                write_options(socket, pane, {
                    STATE: current.get(RESUME) or "WORKING", RESUME: None, ASKED: None,
                })
            return True
        sleep(WATCH_INTERVAL)
    return False


def _start_approval_watcher(environ, event, stamp):
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--watch-approval",
         str(event.get("session_id") or ""), stamp],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, env=dict(environ),
    )


def _start_clear_helper(environ, event, current, now):
    environment = environment_name(
        str(event.get("cwd") or os.getcwd()), os.path.expanduser(environ.get("AI_AGENTS_ROOT") or "~")
    )
    name = done_name(current.get(TITLE), environment, now)
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--clear-after-done",
         str(event.get("session_id") or ""), name, environment],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, env=dict(environ),
    )


def _record(environ, event, current, changes, now):
    """Ledger writes for this event; failures are reported, never raised."""
    name = event.get("hook_event_name")
    session = str(event.get("session_id") or "")
    try:
        if changes.get(STATE) == "DONE":
            write_recap(environ, event, current.get(TITLE, ""), "full",
                        event.get("last_assistant_message") or "", now)
        elif name == "SessionEnd" and current.get(OWNER) == session:
            write_recap(environ, event, current.get(TITLE, ""), "quick", "", now)
    except (OSError, ValueError) as error:
        print("Digits dashboard hook: recap not saved: {}".format(error), file=sys.stderr)


def _saved_state(environ, event):
    """The chat's state file and its saved record; no file outside an environment."""
    environment = environment_name(
        str(event.get("cwd") or os.getcwd()), os.path.expanduser(environ.get("AI_AGENTS_ROOT") or "~")
    )
    if not environment:
        return "", ("", "")
    path = chat_state_path(environ, environment)
    return path, read_chat_state(path)


def _save_state(path, current, event, changes, saved):
    """Save the chat's session and title; failures are reported, never raised."""
    if not path:
        return
    record = state_to_save(current, event, changes, saved)
    if record is None:
        return
    try:
        write_chat_state(path, *record)
    except OSError as error:
        print("Digits dashboard hook: chat state not saved: {}".format(error), file=sys.stderr)


def main(stdin=None, environ=None, now=None, argv=None, stdout=None):
    environ = os.environ if environ is None else environ
    argv = sys.argv[1:] if argv is None else argv
    stdout = sys.stdout if stdout is None else stdout
    pane = environ.get("TMUX_PANE", "")
    socket = socket_path(environ.get("TMUX", ""))
    if not socket or not pane.startswith("%") or not pane[1:].isdigit():
        return 0  # not inside tmux: nothing to publish
    if argv[:1] == ["--clear-after-done"] and len(argv) == 4:
        try:
            clear_after_done(socket, pane, *argv[1:])
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            print("Digits dashboard hook: {}".format(error), file=sys.stderr)
        return 0
    if argv[:1] == ["--watch-approval"] and len(argv) == 3:
        try:
            watch_approval(socket, pane, *argv[1:])
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            print("Digits dashboard hook: {}".format(error), file=sys.stderr)
        return 0
    try:
        event = json.load(stdin if stdin is not None else sys.stdin)
        if not isinstance(event, dict):
            raise ValueError("hook input is not a JSON object")
        # Hooks for parallel tool calls can overlap; serialise read-modify-write.
        with open(_lock_path(socket, pane), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            session, current = read_options(socket, pane)
            if session != SESSION:
                return 0  # a chat outside the dashboard: leave its pane alone
            now = int(time.time()) if now is None else now
            changes = transition(current, event, now)
            output = rename_output(current, event)
            if output and current.get(OWNER) in ("", str(event.get("session_id") or "")):
                changes[RENAME] = None
            else:
                output = None
            state_path, saved = _saved_state(environ, event)
            title = restored_title(current, event, changes, saved)
            if title:
                changes[TITLE] = title
            changes = {k: v for k, v in changes.items() if (v or "") != current.get(k, "")}
            if changes:
                write_options(socket, pane, changes)
            _save_state(state_path, current, event, changes, saved)
            _record(environ, event, current, changes, now)
            if changes.get(STATE) == "DONE":
                _start_clear_helper(environ, event, current, now)
            if changes.get(ASKED):
                _start_approval_watcher(environ, event, changes[ASKED])
        if output:
            stdout.write(json.dumps(output) + "\n")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print("Digits dashboard hook: {}".format(error), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
