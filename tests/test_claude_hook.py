"""Tests for the Claude Code dashboard hook (claude/hooks/env_dashboard.py)."""

import calendar
import importlib.util
import io
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "claude/hooks/env_dashboard.py"
_COUNTER = itertools.count()


def load_hook():
    spec = importlib.util.spec_from_file_location(
        "claude_env_dashboard_{}".format(next(_COUNTER)), str(HOOK)
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hook = load_hook()
OWNER, STATE, SINCE, TOOK, AGENTS = hook.OWNER, hook.STATE, hook.SINCE, hook.TOOK, hook.AGENTS
HOST, RESUME, CLOSING = hook.HOST, hook.RESUME, hook.CLOSING
SESSION = "session-1"


def event(name, **fields):
    return dict({"hook_event_name": name, "session_id": SESSION}, **fields)


class Replay:
    """Apply events to an in-memory option set, as main() does against tmux."""

    def __init__(self, **options):
        self.options = {option: "" for option in hook.OPTIONS}
        self.options.update(options)

    def send(self, payload, now):
        for option, value in hook.transition(dict(self.options), payload, now).items():
            self.options[option] = "" if value is None else value
        return self

    @property
    def state(self):
        return self.options[STATE]


class TransitionTests(unittest.TestCase):
    def test_session_start_claims_pane_as_ready(self):
        replay = Replay(**{STATE: "ERROR", SINCE: "5", TOOK: "3", AGENTS: "x"})
        replay.send(event("SessionStart", source="startup"), 100)
        self.assertEqual(replay.options, {OWNER: SESSION, STATE: "READY", SINCE: "", TOOK: "", AGENTS: "",
                                          HOST: "claude", RESUME: "", CLOSING: "", hook.ASKED: "",
                                          hook.TITLE: ""})

    def test_compaction_keeps_the_running_state(self):
        replay = Replay(**{OWNER: SESSION, STATE: "WORKING", SINCE: "100"})
        replay.send(event("SessionStart", source="compact"), 150)
        self.assertEqual((replay.state, replay.options[SINCE]), ("WORKING", "100"))

    def test_tool_turn_finishes_with_duration(self):
        replay = Replay()
        replay.send(event("SessionStart", source="startup"), 90)
        replay.send(event("UserPromptSubmit", prompt="q"), 100)
        self.assertEqual((replay.state, replay.options[SINCE]), ("WORKING", "100"))
        replay.send(event("PreToolUse", tool_name="Bash", tool_use_id="t1"), 102)
        replay.send(event("PostToolUseFailure", tool_name="Bash", tool_use_id="t1"), 103)
        self.assertEqual((replay.state, replay.options[SINCE]), ("WORKING", "100"))
        replay.send(event("Stop", background_tasks=[]), 175)
        self.assertEqual(
            (replay.state, replay.options[SINCE], replay.options[TOOK]), ("YOUR TURN", "175", "75")
        )

    def test_background_agent_after_stop_is_ignored(self):
        # Captured order: Stop, then SubagentStop from an agent with an empty type.
        replay = Replay(**{OWNER: SESSION, STATE: "WORKING", SINCE: "100"})
        replay.send(event("Stop"), 110)
        replay.send(event("SubagentStop", agent_id="internal", agent_type=""), 112)
        replay.send(event("PreToolUse", agent_id="internal", agent_type="", tool_name="Read"), 112)
        self.assertEqual(replay.state, "YOUR TURN")

    def test_subagents_outlive_the_turn(self):
        # Captured order: Agent tool returns at once, the turn stops, the
        # subagent finishes and its result arrives as a new prompt.
        replay = Replay(**{OWNER: SESSION, STATE: "WORKING", SINCE: "100"})
        replay.send(event("PreToolUse", tool_name="Agent", tool_use_id="a"), 101)
        replay.send(event("PostToolUse", tool_name="Agent", tool_use_id="a"), 101)
        replay.send(event("SubagentStart", agent_id="sub1", agent_type="general-purpose"), 101)
        replay.send(event("PreToolUse", agent_id="sub1", agent_type="general-purpose", tool_name="Bash"), 102)
        self.assertEqual(replay.state, "WORKING")
        replay.send(event("Stop"), 103)
        self.assertEqual((replay.state, replay.options[SINCE]), ("SUBAGENTS", "100"))
        replay.send(event("SubagentStop", agent_id="sub1", agent_type="general-purpose"), 130)
        self.assertEqual((replay.state, replay.options[TOOK]), ("YOUR TURN", "30"))
        self.assertEqual(replay.options[AGENTS], "")
        replay.send(event("UserPromptSubmit", prompt="<result>"), 131)
        self.assertEqual((replay.state, replay.options[SINCE]), ("WORKING", "131"))

    def test_prompts_start_a_fresh_run_unless_mid_turn(self):
        replay = Replay(**{OWNER: SESSION, STATE: "SUBAGENTS", SINCE: "100", AGENTS: "sub1 sub2"})
        replay.send(event("SubagentStop", agent_id="sub1", agent_type="Explore"), 120)
        self.assertEqual((replay.state, replay.options[AGENTS]), ("SUBAGENTS", "sub2"))
        replay.send(event("UserPromptSubmit", prompt="next"), 121)
        self.assertEqual((replay.state, replay.options[SINCE]), ("WORKING", "121"))
        replay.send(event("UserPromptSubmit", prompt="queued"), 125)
        self.assertEqual((replay.state, replay.options[SINCE]), ("WORKING", "121"))

    def test_question_tool_shows_question_until_answered(self):
        replay = Replay(**{OWNER: SESSION, HOST: "claude", STATE: "WORKING", SINCE: "100"})
        replay.send(event("PreToolUse", tool_name="AskUserQuestion"), 110)
        self.assertEqual((replay.state, replay.options[RESUME]), ("QUESTION", "WORKING"))
        # The dialog may also raise a permission prompt; it stays a question.
        replay.send(event("PermissionRequest", tool_name="AskUserQuestion"), 111)
        replay.send(event("Notification", notification_type="permission_prompt"), 112)
        self.assertEqual(replay.state, "QUESTION")
        replay.send(event("PostToolUse", tool_name="AskUserQuestion"), 140)
        self.assertEqual((replay.state, replay.options[SINCE], replay.options[RESUME]), ("WORKING", "100", ""))
        # Any other approval is still NEEDS YOU.
        replay.send(event("PermissionRequest", tool_name="Bash"), 150)
        self.assertEqual(replay.state, "NEEDS YOU")

    def test_subagent_question_resumes_the_run(self):
        replay = Replay(**{OWNER: SESSION, HOST: "claude", STATE: "SUBAGENTS", SINCE: "100", AGENTS: "sub1"})
        child = {"agent_id": "sub1", "agent_type": "general-purpose"}
        replay.send(event("PreToolUse", tool_name="AskUserQuestion", **child), 110)
        self.assertEqual((replay.state, replay.options[RESUME]), ("QUESTION", "SUBAGENTS"))
        replay.send(event("PostToolUse", tool_name="AskUserQuestion", **child), 130)
        self.assertEqual((replay.state, replay.options[SINCE]), ("SUBAGENTS", "100"))

    def test_subagent_permission_prompt_needs_you(self):
        replay = Replay(**{OWNER: SESSION, STATE: "SUBAGENTS", SINCE: "100", AGENTS: "sub1"})
        replay.send(event("PermissionRequest", agent_id="sub1", agent_type="general-purpose"), 110)
        self.assertEqual(replay.state, "NEEDS YOU")

    def test_subagent_tool_after_permission_resumes_the_run(self):
        # Foreground subagent: approval shows NEEDS YOU, the subagent's next
        # tool event (proof the approval was given) restores WORKING.
        replay = Replay(**{OWNER: SESSION, HOST: "claude", STATE: "WORKING", SINCE: "100", AGENTS: "sub1"})
        child = {"agent_id": "sub1", "agent_type": "general-purpose"}
        replay.send(event("PermissionRequest", **child), 110)
        self.assertEqual((replay.state, replay.options[RESUME]), ("NEEDS YOU", "WORKING"))
        replay.send(event("PostToolUse", tool_name="Bash", **child), 130)
        self.assertEqual((replay.state, replay.options[RESUME], replay.options[SINCE]), ("WORKING", "", "100"))
        # Background subagent after the turn: back to SUBAGENTS, and its end
        # finishes the run even if it ends while still waiting for approval.
        replay = Replay(**{OWNER: SESSION, HOST: "claude", STATE: "SUBAGENTS", SINCE: "100", AGENTS: "sub1"})
        replay.send(event("Notification", notification_type="permission_prompt", **child), 110)
        replay.send(event("PreToolUse", tool_name="Read", **child), 120)
        self.assertEqual(replay.state, "SUBAGENTS")
        replay.send(event("PermissionRequest", **child), 130)
        replay.send(event("SubagentStop", **child), 160)
        self.assertEqual((replay.state, replay.options[TOOK], replay.options[RESUME]), ("YOUR TURN", "60", ""))

    def test_every_input_notification_needs_you(self):
        for kind in hook.INPUT_NOTIFICATIONS:
            replay = Replay(**{OWNER: SESSION, HOST: "claude", STATE: "WORKING", SINCE: "100"})
            replay.send(event("Notification", notification_type=kind), 110)
            self.assertEqual(replay.state, "NEEDS YOU", kind)
        self.assertIn("agent_needs_input", hook.INPUT_NOTIFICATIONS)

    def test_only_a_permission_prompt_is_stamped_for_the_watcher(self):
        replay = Replay(**{OWNER: SESSION, HOST: "claude", STATE: "WORKING", SINCE: "100"})
        replay.send(event("PreToolUse", tool_name="AskUserQuestion"), 110)
        self.assertEqual((replay.state, replay.options[hook.ASKED]), ("QUESTION", ""))
        replay = Replay(**{OWNER: SESSION, HOST: "claude", STATE: "WORKING", SINCE: "100",
                           hook.ASKED: "90"})
        replay.send(event("Notification", notification_type="permission_prompt"), 111)
        self.assertEqual((replay.state, replay.options[hook.ASKED]), ("NEEDS YOU", "111"))

    def test_child_session_start_never_resets_the_pane(self):
        replay = Replay(**{OWNER: SESSION, HOST: "claude", STATE: "WORKING", SINCE: "100"})
        before = dict(replay.options)
        replay.send(event("SessionStart", source="startup", agent_id="sub1", agent_type="general-purpose"), 110)
        self.assertEqual(replay.options, before)

    def test_claim_marks_the_pane_as_claude(self):
        replay = Replay()
        replay.send(event("PreToolUse", tool_name="Read"), 100)
        self.assertEqual((replay.options[OWNER], replay.options[HOST]), (SESSION, "claude"))
        # A pane claimed before the marker existed gets it on the next event.
        replay = Replay(**{OWNER: SESSION, STATE: "WORKING", SINCE: "100"})
        replay.send(event("PostToolUse", tool_name="Read"), 110)
        self.assertEqual(replay.options[HOST], "claude")
        replay.send(event("SessionStart", source="compact"), 120)
        self.assertEqual(replay.options[HOST], "claude")

    def test_stop_with_other_background_task_types_is_your_turn(self):
        replay = Replay(**{OWNER: SESSION, STATE: "WORKING", SINCE: "100"})
        replay.send(event("Stop", background_tasks=[{"type": "monitor", "status": "running"}]), 110)
        self.assertEqual(replay.state, "YOUR TURN")

    def test_stop_with_running_background_agent_task(self):
        replay = Replay(**{OWNER: SESSION, STATE: "WORKING", SINCE: "100"})
        replay.send(event("Stop", background_tasks=[{"type": "agent", "status": "running"}]), 110)
        self.assertEqual(replay.state, "SUBAGENTS")

    def test_stop_with_only_a_background_shell_is_your_turn(self):
        replay = Replay(**{OWNER: SESSION, STATE: "WORKING", SINCE: "100"})
        shell = {"id": "b1", "type": "shell", "status": "running", "command": "sleep 20"}
        replay.send(event("Stop", background_tasks=[shell]), 110)
        self.assertEqual(replay.state, "YOUR TURN")

    def test_permission_needs_you_until_the_tool_runs(self):
        replay = Replay(**{OWNER: SESSION, STATE: "WORKING", SINCE: "100"})
        replay.send(event("PermissionRequest", tool_name="Bash"), 105)
        self.assertEqual((replay.state, replay.options[hook.ASKED]), ("NEEDS YOU", "105"))
        replay.send(event("PostToolUse", tool_name="Bash"), 140)
        self.assertEqual((replay.state, replay.options[SINCE]), ("WORKING", "100"))
        for kind in ("permission_prompt", "elicitation_dialog"):
            replay.send(event("Notification", notification_type=kind), 141)
            self.assertEqual(replay.state, "NEEDS YOU")

    def test_idle_prompt_finishes_a_turn_that_never_stopped(self):
        replay = Replay(**{OWNER: SESSION, STATE: "WORKING", SINCE: "100"})
        replay.send(event("Notification", notification_type="idle_prompt"), 160)
        self.assertEqual((replay.state, replay.options[TOOK]), ("YOUR TURN", "60"))
        before = dict(replay.options)
        replay.send(event("Notification", notification_type="idle_prompt"), 220)
        self.assertEqual(replay.options, before)
        replay = Replay(**{OWNER: SESSION, STATE: "NEEDS YOU", SINCE: "100"})
        replay.send(event("Notification", notification_type="idle_prompt"), 160)
        self.assertEqual(replay.state, "NEEDS YOU")

    def test_digits_done_recap_finishes_as_done(self):
        replay = Replay(**{OWNER: SESSION, STATE: "YOUR TURN", SINCE: "50", hook.TITLE: "Fix flaky test",
                           hook.WAITING_REASON: "review", hook.WAITING_OWNER: SESSION})
        replay.send(event("UserPromptSubmit", prompt=" /digits:done\n"), 100)
        self.assertEqual((replay.state, replay.options[CLOSING]), ("WORKING", "1"))
        replay.send(event("Stop"), 112)
        self.assertEqual(
            (replay.state, replay.options[TOOK], replay.options[SINCE], replay.options[CLOSING]),
            ("DONE", "12", "112", ""),
        )
        # The finished task's title and waiting reason are dropped.
        for option in (hook.TITLE, hook.WAITING_REASON, hook.WAITING_OWNER):
            self.assertEqual(replay.options[option], "", option)
        replay.send(event("Notification", notification_type="idle_prompt"), 200)
        self.assertEqual(replay.state, "DONE")
        # /clear starts a new session, which resets the pane to READY.
        replay.send(dict(event("SessionStart", source="clear"), session_id="session-2"), 210)
        self.assertEqual(replay.state, "READY")

    def test_other_prompts_never_finish_as_done(self):
        for prompt in ("/digits:done please", "explain /digits:done", "/digits:standup-update"):
            with self.subTest(prompt=prompt):
                replay = Replay(**{OWNER: SESSION, hook.TITLE: "Task"})
                replay.send(event("UserPromptSubmit", prompt=prompt), 100)
                replay.send(event("Stop"), 110)
                self.assertEqual((replay.state, replay.options[hook.TITLE]), ("YOUR TURN", "Task"))
        # A later prompt, a failure or a busy Stop cancels the pending DONE.
        replay = Replay(**{OWNER: SESSION})
        replay.send(event("UserPromptSubmit", prompt="/digits:done"), 100)
        replay.send(event("UserPromptSubmit", prompt="actually, one more thing"), 101)
        replay.send(event("Stop"), 110)
        self.assertEqual(replay.state, "YOUR TURN")
        replay.send(event("UserPromptSubmit", prompt="/digits:done"), 120)
        replay.send(event("StopFailure"), 121)
        self.assertEqual((replay.state, replay.options[CLOSING]), ("ERROR", ""))
        replay.send(event("UserPromptSubmit", prompt="/digits:done"), 130)
        replay.send(event("Stop", background_tasks=[{"type": "agent", "status": "running"}]), 131)
        self.assertEqual((replay.state, replay.options[CLOSING]), ("SUBAGENTS", ""))

    def test_stop_failure_is_error(self):
        replay = Replay(**{OWNER: SESSION, STATE: "WORKING", SINCE: "100", AGENTS: "sub1"})
        replay.send(event("StopFailure", error="rate_limit"), 110)
        self.assertEqual((replay.state, replay.options[AGENTS]), ("ERROR", ""))

    def test_other_owner_is_left_alone(self):
        replay = Replay(**{OWNER: "other", STATE: "WORKING", SINCE: "100"})
        for name in ("UserPromptSubmit", "Stop", "SessionEnd", "StopFailure"):
            self.assertEqual(hook.transition(dict(replay.options), event(name), 120), {}, name)

    def test_unclaimed_pane_is_claimed_by_any_event(self):
        replay = Replay()
        replay.send(event("UserPromptSubmit", prompt="q"), 100)
        self.assertEqual((replay.options[OWNER], replay.state), (SESSION, "WORKING"))

    def test_session_end_clears_only_its_own_pane(self):
        replay = Replay(**{OWNER: SESSION, STATE: "YOUR TURN", SINCE: "100", TOOK: "4"})
        replay.send(event("SessionEnd", reason="exit"), 120)
        self.assertEqual(set(replay.options.values()), {""})
        self.assertEqual(hook.transition(Replay().options, event("SessionEnd"), 120), {})

    def test_only_a_new_or_cleared_chat_drops_its_title(self):
        title = {hook.TITLE: "Fix flaky test"}
        for source in ("startup", "clear"):
            cleared = hook.transition(dict(Replay(**{OWNER: SESSION}).options, **title),
                                      event("SessionStart", source=source), 100)
            self.assertIn(hook.TITLE, cleared, source)
            self.assertIsNone(cleared[hook.TITLE], source)
            self.assertEqual(cleared[STATE], "READY", source)
        for source in ("resume", "compact", "fork"):
            changes = hook.transition(dict(Replay(**{OWNER: SESSION}).options, **title),
                                      event("SessionStart", source=source), 100)
            self.assertNotIn(hook.TITLE, changes, source)
        for source in ("startup", "clear"):
            child = event("SessionStart", source=source, agent_id="sub1", agent_type="general-purpose")
            self.assertEqual(hook.transition(dict(Replay().options, **title), child, 100), {})
        for name in ("SessionEnd", "Stop", "UserPromptSubmit", "StopFailure"):
            changes = hook.transition(dict(Replay(**{OWNER: SESSION}).options, **title), event(name), 100)
            self.assertNotIn(hook.TITLE, changes, name)

    def test_unknown_events_change_nothing(self):
        self.assertEqual(hook.transition(Replay().options, event("PreCompact"), 1), {})


@unittest.skipUnless(shutil.which("tmux"), "tmux is required")
class DoneHelperTests(unittest.TestCase):
    def test_environment_name(self):
        root = tempfile.mkdtemp(prefix="digits-env-")
        self.addCleanup(shutil.rmtree, root, True)
        for folder in ("left_pinky/repo/sub", "right_ring", "notes/left_pinky"):
            os.makedirs(os.path.join(root, folder))
        self.assertEqual(hook.environment_name(os.path.join(root, "left_pinky/repo/sub"), root), "left-pinky")
        self.assertEqual(hook.environment_name(os.path.join(root, "right_ring"), root), "right-ring")
        self.assertEqual(hook.environment_name(os.path.join(root, "notes/left_pinky"), root), "")
        self.assertEqual(hook.environment_name(root, root), "")
        self.assertEqual(hook.environment_name("", root), "")

    def test_done_name(self):
        self.assertEqual(hook.done_name("Fix  flaky\ttest", "left-pinky", 0), "[DONE] Fix flaky test")
        self.assertEqual(hook.done_name("x" * 200, "", 0), "[DONE] " + "x" * hook.MAX_DONE_NAME)
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(1800000000))
        self.assertEqual(hook.done_name("", "left-pinky", 1800000000), "[DONE] left-pinky " + stamp)
        self.assertEqual(hook.done_name("\x1b[31m", "", 1800000000), "[DONE] [31m")

    def test_composer_is_empty(self):
        prompt = "\x1b[39m\u276f\u00a0"
        self.assertTrue(hook.composer_is_empty(["\u276f earlier prompt", prompt]))
        self.assertTrue(hook.composer_is_empty([prompt + '\x1b[2mTry "refactor <filepath>"\x1b[0m']))
        self.assertFalse(hook.composer_is_empty([prompt + "half-typed"]))
        self.assertFalse(hook.composer_is_empty([prompt + "\x1b[2mTry\x1b[0m typed"]))
        self.assertFalse(hook.composer_is_empty(["no prompt line"]))

    def test_rename_output(self):
        current = {hook.RENAME: "left-pinky"}
        prompt = event("UserPromptSubmit", prompt="q")
        self.assertEqual(hook.rename_output(current, prompt), {
            "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "sessionTitle": "left-pinky"}})
        self.assertIsNone(hook.rename_output(current, dict(prompt, session_title="left-pinky")))
        self.assertIsNone(hook.rename_output(current, event("Stop")))
        self.assertIsNone(hook.rename_output({}, prompt))

    def test_done_stop_starts_the_clear_helper_once(self):
        recaps = tempfile.mkdtemp(prefix="digits-recaps-")
        self.addCleanup(shutil.rmtree, recaps, True)
        environ = {"TMUX": "/tmp/sock,1,0", "TMUX_PANE": "%1", "DIGITS_RECAPS_DIR": recaps}
        current = {option: "" for option in hook.READ_OPTIONS}
        current.update({OWNER: SESSION, HOST: "claude", STATE: "WORKING", SINCE: "100", CLOSING: "1",
                        hook.TITLE: "Fix flaky test"})
        with mock.patch.object(hook, "read_options", return_value=("ai-agents", current)), \
                mock.patch.object(hook, "write_options"), \
                mock.patch.object(hook.subprocess, "Popen") as popen:
            hook.main(io.StringIO(json.dumps(event("Stop", cwd="/nowhere"))), environ, 112, argv=[])
            args = popen.call_args[0][0]
            self.assertEqual(args[2:], ["--clear-after-done", SESSION, "[DONE] Fix flaky test", ""])
            self.assertTrue(popen.call_args[1]["start_new_session"])
            current[CLOSING] = ""
            hook.main(io.StringIO(json.dumps(event("Stop"))), environ, 113, argv=[])
            self.assertEqual(popen.call_count, 1)


def write_transcript(folder, records):
    path = os.path.join(folder, "transcript.jsonl")
    with open(path, "w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")
        handle.write('{"cut at the window edge"\n')
    return path


TRANSCRIPT = [
    {"type": "custom-title", "customTitle": "left-pinky"},
    {"type": "user", "timestamp": "2026-11-18T23:30:00.000Z", "cwd": "/w/left_pinky/repo",
     "gitBranch": "feat/x", "message": {"content": "<system-reminder>context</system-reminder>"}},
    {"type": "user", "timestamp": "2026-11-18T23:30:05.000Z", "message": {"content": "Fix the flaky test"}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "Looking."}]}},
    {"type": "assistant", "isSidechain": True, "message": {"content": [{"type": "text", "text": "subagent"}]}},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"},
                                                  {"type": "text", "text": "Fixed and tested."}]}},
]


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="digits-ledger-")
        self.addCleanup(shutil.rmtree, self.root, True)
        os.makedirs(os.path.join(self.root, "agents", "left_pinky", "repo"))
        self.recaps = os.path.join(self.root, "recaps")
        self.environ = {"DIGITS_RECAPS_DIR": self.recaps, "AI_AGENTS_ROOT": os.path.join(self.root, "agents")}
        self.transcript = write_transcript(self.root, TRANSCRIPT)

    def read(self, path):
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def test_transcript_facts(self):
        facts = hook.transcript_facts(self.transcript)
        self.assertEqual(facts, {
            "started": "2026-11-18T23:30:00.000Z", "cwd": "/w/left_pinky/repo", "branch": "feat/x",
            "first_request": "Fix the flaky test", "last_reply": "Fixed and tested.",
        })
        self.assertEqual(hook.transcript_facts("")["first_request"], "")

    def test_ledger_file_uses_the_local_start_date_and_reuses_records(self):
        utc = calendar.timegm((2026, 11, 18, 23, 30, 0, 0, 0, 0))
        day = time.strftime("%Y/%m/%d", time.localtime(utc))
        path = hook.ledger_file(self.recaps, "left-pinky", "s1", "2026-11-18T23:30:00.000Z", utc + 86400 * 3)
        self.assertEqual(path, os.path.join(self.recaps, day, "left-pinky--s1.md"))
        later = hook.ledger_file(self.recaps, "", "s2", "", utc)
        self.assertEqual(later, os.path.join(self.recaps, day, "claude--s2.md"))
        os.makedirs(os.path.dirname(path))
        open(path, "w").close()
        self.assertEqual(hook.ledger_file(self.recaps, "left-pinky", "s1", "", utc), path)

    def test_quick_note_then_full_recap_wins(self):
        cwd = os.path.join(self.root, "agents", "left_pinky", "repo")
        end = dict(event("SessionEnd", reason="prompt_input_exit"), transcript_path=self.transcript, cwd=cwd)
        quick = hook.write_recap(self.environ, end, "Flaky test", "quick", "", 1795132000)
        text = self.read(quick)
        self.assertTrue(quick.endswith("left-pinky--session-1.md"))
        for line in ('environment: "left-pinky"', 'title: "Flaky test"', 'branch: "feat/x"',
                     'ended_by: "prompt_input_exit"', 'recap: "quick"',
                     "- First request: Fix the flaky test", "- Last reply: Fixed and tested."):
            self.assertIn(line, text)
        done = dict(event("Stop"), transcript_path=self.transcript, cwd=cwd)
        full = hook.write_recap(self.environ, done, "Flaky test", "full", "- Fixed it\n- Tests pass", 1795132100)
        self.assertEqual(full, quick)
        self.assertIn('recap: "full"', self.read(full))
        self.assertIn("- Fixed it\n- Tests pass\n", self.read(full))
        # The SessionEnd that follows (for example our /clear) keeps the full recap.
        self.assertEqual(hook.write_recap(self.environ, end, "", "quick", "", 1795132200), "")
        self.assertIn('recap: "full"', self.read(full))
        self.assertEqual(os.listdir(os.path.dirname(full)), ["left-pinky--session-1.md"])

    def test_nothing_is_recorded_without_a_request_or_a_safe_id(self):
        empty = write_transcript(self.root, TRANSCRIPT[:2])
        self.assertEqual(hook.write_recap(self.environ, dict(event("SessionEnd"), transcript_path=empty),
                                          "", "quick", "", 1), "")
        self.assertEqual(hook.write_recap(self.environ, dict(event("Stop"), session_id="../x"),
                                          "", "full", "recap", 1), "")
        self.assertFalse(os.path.exists(self.recaps))


SCREENS = REPO / "tests" / "fixtures" / "claude-screens"


class ApprovalDetectorTests(unittest.TestCase):
    """prompt_answered against real Claude Code screens (captured with capture-pane -e)."""

    def test_dialog_and_running_screens(self):
        dialog = (SCREENS / "permission-dialog.ansi").read_text(encoding="utf-8")
        running = (SCREENS / "permission-running.ansi").read_text(encoding="utf-8")
        self.assertFalse(hook.prompt_answered(dialog))
        self.assertTrue(hook.prompt_answered(running))

    def test_composer_and_footer_are_both_needed(self):
        rule = "\x1b[38;5;244m" + "─" * 40 + "\x1b[39m"
        named = "─" * 40 + " left-middle ─"
        footer = "  auto mode on · esc to interrupt"
        cases = (
            ("\n".join(["output", rule, "❯ ", rule, footer]), True),
            ("\n".join(["output", named, "❯ half typed", rule, footer]), True),
            ("\n".join(["output", rule, "❯ ", rule, "  ? for shortcuts"]), False),
            ("\n".join(["output", rule, " Do you want to proceed?", " ❯ 1. Yes", footer]), False),
            ("\n".join([rule, " Bash command", rule, footer]), False),
            ("", False),
        )
        for screen, expected in cases:
            with self.subTest(screen=screen):
                self.assertEqual(hook.prompt_answered(screen), expected)


class ChatStateTests(unittest.TestCase):
    UUID = "0c0ffee0-1234-4abc-8def-0123456789ab"

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="digits-chat-state-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)

    def test_path_read_and_write(self):
        environ = {"DIGITS_STATE_DIR": str(self.root)}
        path = hook.chat_state_path(environ, "left-ring")
        self.assertEqual(path, str(self.root / "chats" / "left_ring"))
        self.assertEqual(hook.chat_state_path({}, "left_ring"),
                         os.path.expanduser("~/.local/state/digits/chats/left_ring"))
        self.assertEqual(hook.read_chat_state(path), ("", ""))
        hook.write_chat_state(path, self.UUID, "  Fix\n flaky   test ")
        self.assertEqual(hook.read_chat_state(path), (self.UUID, "Fix flaky test"))
        Path(path).write_text("not-a-session\tTitle\n")
        self.assertEqual(hook.read_chat_state(path), ("", ""))

    def test_restored_title(self):
        saved = (self.UUID, "Saved title")
        start = dict(event("SessionStart", source="resume"), session_id=self.UUID)
        restore = hook.restored_title
        self.assertEqual(restore({}, start, {}, saved), "Saved title")
        self.assertEqual(restore({}, dict(start, source="compact"), {}, saved), "Saved title")
        self.assertEqual(restore({hook.TITLE: ""}, start, {hook.TITLE: None}, saved), "Saved title")
        for current, payload, changes, stored in (
            ({hook.TITLE: "Live title"}, start, {}, saved),
            ({}, dict(start, source="startup"), {}, saved),
            ({}, dict(start, source="clear"), {}, saved),
            ({}, dict(start, source="fork"), {}, saved),
            ({}, dict(start, agent_id="a1"), {}, saved),
            ({}, dict(start, session_id="other"), {}, saved),
            ({}, start, {}, (self.UUID, "")),
            ({}, dict(start, hook_event_name="Stop"), {}, saved),
        ):
            with self.subTest(payload=payload, current=current, stored=stored):
                self.assertIsNone(restore(current, payload, changes, stored))

    def test_state_to_save(self):
        save = hook.state_to_save
        payload = dict(event("PostToolUse"), session_id=self.UUID)
        mine = {OWNER: self.UUID, hook.TITLE: "Task"}
        self.assertEqual(save(mine, payload, {}, ("", "")), (self.UUID, "Task"))
        self.assertIsNone(save(mine, payload, {}, (self.UUID, "Task")))
        self.assertEqual(save(mine, payload, {hook.TITLE: None}, (self.UUID, "Task")), (self.UUID, ""))
        self.assertEqual(save({}, payload, {OWNER: self.UUID}, ("", "")), (self.UUID, ""))
        self.assertIsNone(save({OWNER: "someone-else"}, payload, {}, ("", "")))
        self.assertIsNone(save(mine, dict(payload, agent_id="a1"), {}, ("", "")))
        self.assertIsNone(save(mine, event("PostToolUse"), {}, ("", "")))  # not a session id
        # SessionEnd unsets the owner: the record is kept for a later resume.
        self.assertIsNone(save(mine, payload, {OWNER: None}, (self.UUID, "Task")))


class TmuxTests(unittest.TestCase):
    """main() against an isolated tmux server running the real dashboard formats."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="digits-claude-hook-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.socket = str(self.root / "tmux.sock")
        self.env = dict(os.environ, HOME=str(self.root), TMUX="")
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "ai-agents", "-x", "200", "-y", "40", "/bin/sh")
        self.addCleanup(self.tmux_quiet, "kill-server")
        self.tmux("source-file", str(REPO / "terminal/ai-agents.conf"))
        self.pane = self.tmux("display-message", "-p", "-t", "ai-agents:", "#{pane_id}")
        self.environ = {"TMUX": "{},1,0".format(self.socket), "TMUX_PANE": self.pane,
                        "DIGITS_RECAPS_DIR": str(self.root / "recaps"), "AI_AGENTS_ROOT": str(self.root),
                        "DIGITS_STATE_DIR": str(self.root / "state")}

    def tmux(self, *args):
        result = subprocess.run(
            ["tmux", "-S", self.socket, *args], capture_output=True, text=True,
            env=self.env, stdin=subprocess.DEVNULL, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def tmux_quiet(self, *args):
        subprocess.run(["tmux", "-S", self.socket, *args], capture_output=True, env=self.env)

    def evaluate(self, text):
        return self.tmux("display-message", "-p", "-t", self.pane, text)

    def poll(self, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return predicate()

    def send(self, payload, now):
        self.assertEqual(hook.main(io.StringIO(json.dumps(payload)), self.environ, now), 0)

    def test_dashboard_renders_the_published_states(self):
        # Claude Code is not a shell, so stand in a foreground program for it.
        self.tmux("send-keys", "-t", self.pane, "sleep 60", "Enter")
        self.assertTrue(self.poll(lambda: self.evaluate("#{pane_current_command}") == "sleep"))
        self.assertEqual(self.evaluate("#{E:@hand-status-state}"), "WORKING")  # unclaimed
        self.send(event("SessionStart", source="startup"), 100)
        self.assertEqual(self.evaluate("#{@env-dashboard-owner}"), SESSION)
        self.assertEqual(self.evaluate("#{E:@hand-status-state}"), "READY")
        self.send(event("UserPromptSubmit", prompt="q"), 100)
        self.send(event("PermissionRequest", tool_name="Bash"), 101)
        self.assertEqual(self.evaluate("#{E:@hand-status-state}"), "NEEDS YOU")
        self.send(event("PostToolUse", tool_name="Bash"), 102)
        self.send(event("PreToolUse", tool_name="AskUserQuestion"), 103)
        self.assertEqual(self.evaluate("#{E:@hand-status-state}"), "QUESTION")
        self.assertEqual(self.evaluate("#{E:@hand-status-state-style}"), "#[fg=colour213]")
        self.send(event("PostToolUse", tool_name="AskUserQuestion"), 104)
        self.send(event("Stop"), 175)
        self.assertEqual(self.evaluate("#{E:@hand-status-state}"), "YOUR TURN")
        self.assertEqual(self.evaluate("#{@env-copilot-took}"), "75")
        self.assertTrue(self.evaluate("#{E:@hand-status-timer}").startswith("1m15s @"))
        self.send(event("SubagentStop", agent_id="internal", agent_type=""), 177)
        self.assertEqual(self.evaluate("#{E:@hand-status-state}"), "YOUR TURN")
        self.send(event("SessionEnd", reason="exit"), 180)
        for option in hook.OPTIONS:
            self.assertEqual(self.evaluate("#{%s}" % option), "", option)

    def test_done_recap_renders_and_clears_the_pane_for_reuse(self):
        # A stand-in for Claude Code's idle input line, then cat to echo what is typed.
        self.tmux("send-keys", "-t", self.pane,
                  "printf '\\342\\235\\257 \\033[2mTry it\\033[0m\\n'; exec cat", "Enter")
        self.assertTrue(self.poll(lambda: self.evaluate("#{pane_current_command}") == "cat"))
        self.tmux("set-option", "-p", "-t", self.pane, hook.TITLE, "Fix flaky test")
        with mock.patch.object(hook, "_start_clear_helper") as start:
            self.send(event("SessionStart", source="resume"), 100)
            self.send(event("UserPromptSubmit", prompt="/digits:done"), 178)
            self.send(event("Stop"), 188)
        self.assertEqual(start.call_count, 1)
        self.assertEqual(self.evaluate("#{E:@hand-status-state}"), "DONE")
        self.assertEqual(self.evaluate("#{E:@hand-status-state-style}"), "#[fg=colour114]")
        self.assertTrue(self.evaluate("#{E:@hand-status-timer}").startswith("10s @"))
        self.assertEqual(self.evaluate("#{%s}" % hook.TITLE), "")
        records = [os.path.join(d, f) for d, _, fs in os.walk(self.root / "recaps") for f in fs]
        self.assertEqual(len(records), 1)
        with open(records[0], encoding="utf-8") as handle:
            self.assertIn('title: "Fix flaky test"', handle.read())
        typed = hook.clear_after_done(self.socket, self.pane, SESSION, "[DONE] Fix flaky test", "left-pinky",
                                      sleep=lambda seconds: None)
        self.assertTrue(typed)
        self.assertTrue(self.poll(lambda: "/clear [DONE] Fix flaky test" in self.tmux("capture-pane", "-p", "-t", self.pane)))
        self.assertEqual(self.evaluate("#{%s}" % hook.RENAME), "left-pinky")
        # The fresh conversation's first prompt restores the name, once.
        self.send(dict(event("SessionStart", source="clear"), session_id="session-2"), 200)
        out = io.StringIO()
        payload = dict(event("UserPromptSubmit", prompt="next task"), session_id="session-2")
        hook.main(io.StringIO(json.dumps(payload)), self.environ, 201, argv=[], stdout=out)
        self.assertEqual(json.loads(out.getvalue())["hookSpecificOutput"]["sessionTitle"], "left-pinky")
        self.assertEqual(self.evaluate("#{%s}" % hook.RENAME), "")

    def test_clear_helper_types_nothing_unless_safe(self):
        self.tmux("send-keys", "-t", self.pane, "printf '\\342\\235\\257 typed\\n'; exec cat", "Enter")
        self.assertTrue(self.poll(lambda: self.evaluate("#{pane_current_command}") == "cat"))
        no_wait = dict(sleep=lambda seconds: None)
        self.tmux("set-option", "-p", "-t", self.pane, OWNER, SESSION)
        self.tmux("set-option", "-p", "-t", self.pane, STATE, "DONE")
        # Text in the input line, another owner, a state other than DONE.
        self.assertFalse(hook.clear_after_done(self.socket, self.pane, SESSION, "[DONE] x", "", **no_wait))
        self.assertFalse(hook.clear_after_done(self.socket, self.pane, "other", "[DONE] x", "", **no_wait))
        self.tmux("set-option", "-p", "-t", self.pane, STATE, "WORKING")
        self.assertFalse(hook.clear_after_done(self.socket, self.pane, SESSION, "[DONE] x", "", **no_wait))
        self.assertNotIn("/clear", self.tmux("capture-pane", "-p", "-t", self.pane))
        self.assertEqual(self.evaluate("#{%s}" % hook.RENAME), "")

    def test_startup_and_clear_unset_the_chat_title_but_resume_keeps_it(self):
        self.tmux("set-option", "-p", "-t", self.pane, hook.TITLE, "Old task")
        self.send(event("SessionStart", source="startup"), 99)
        self.assertEqual(self.evaluate("#{%s}" % hook.TITLE), "")
        self.tmux("set-option", "-p", "-t", self.pane, hook.TITLE, "Fix flaky test")
        self.send(event("SessionStart", source="compact"), 100)
        self.send(event("SessionStart", source="fork"), 101)
        self.send(event("SessionEnd", reason="exit"), 102)
        self.send(event("SessionStart", source="resume"), 103)
        self.assertEqual(self.evaluate("#{%s}" % hook.TITLE), "Fix flaky test")
        self.send(event("SessionStart", source="clear"), 104)
        self.assertEqual(self.evaluate("#{%s}" % hook.TITLE), "")
        self.assertEqual(self.evaluate("#{@env-copilot-state}"), "READY")
        self.send(event("SessionStart", source="clear"), 105)  # already unset: no error

    def show_screen(self, name):
        """Replace the pane's process with one that draws a captured screen and waits."""
        self.tmux("respawn-pane", "-k", "-t", self.pane,
                  "printf '\\033[2J\\033[H'; cat '{}'; sleep 600".format(SCREENS / name))
        marker = "Do you want to proceed" if "dialog" in name else "esc to interrupt"
        self.assertTrue(self.poll(lambda: marker in self.tmux("capture-pane", "-p", "-t", self.pane)))

    def needs_you(self, stamp="500", resume="WORKING"):
        for option, value in ((hook.OWNER, SESSION), (hook.HOST, "claude"), (hook.STATE, "NEEDS YOU"),
                              (hook.ASKED, stamp), (hook.RESUME, resume)):
            self.tmux("set-option", "-p", "-t", self.pane, option, value)

    def watch(self, sleep):
        socket = hook.socket_path(self.environ["TMUX"])
        return hook.watch_approval(socket, self.pane, SESSION, "500", sleep=sleep)

    def test_approval_watcher_restores_the_running_state(self):
        self.show_screen("permission-dialog.ansi")
        self.needs_you(resume="SUBAGENTS")
        ticks = []

        def sleep(_seconds):
            ticks.append(1)
            if len(ticks) == 2:  # the user approves; the tool starts running
                self.show_screen("permission-running.ansi")

        self.assertTrue(self.watch(sleep))
        self.assertEqual(self.evaluate("#{@env-copilot-state}|#{@env-claude-resume}|#{@env-claude-asked}"),
                         "SUBAGENTS||")

    def test_approval_watcher_needs_to_see_the_dialog_first(self):
        # The hook can run before the dialog is drawn: a running screen alone proves nothing.
        self.show_screen("permission-running.ansi")
        self.needs_you()
        clock = iter(range(0, 10 ** 6, 1000))
        socket = hook.socket_path(self.environ["TMUX"])
        restored = hook.watch_approval(socket, self.pane, SESSION, "500",
                                       sleep=lambda _s: None, clock=lambda: next(clock))
        self.assertFalse(restored)
        self.assertEqual(self.evaluate("#{@env-copilot-state}"), "NEEDS YOU")

    def test_approval_watcher_stops_when_the_prompt_changes(self):
        self.show_screen("permission-dialog.ansi")
        self.needs_you()

        def another_prompt(_seconds):
            self.tmux("set-option", "-p", "-t", self.pane, hook.ASKED, "501")
            self.show_screen("permission-running.ansi")

        self.assertFalse(self.watch(another_prompt))
        self.assertEqual(self.evaluate("#{@env-copilot-state}|#{@env-claude-asked}"), "NEEDS YOU|501")

    def test_needs_you_starts_one_watcher_and_question_none(self):
        with mock.patch.object(hook, "_start_approval_watcher") as start:
            self.send(event("SessionStart", source="startup"), 100)
            self.send(event("UserPromptSubmit", prompt="go"), 101)
            self.send(event("PermissionRequest", tool_name="Bash"), 102)
            self.send(event("Notification", notification_type="permission_prompt"), 102)
            self.send(event("PreToolUse", tool_name="AskUserQuestion"), 103)
        self.assertEqual([c.args[1:] for c in start.call_args_list],
                         [(event("PermissionRequest", tool_name="Bash"), "102")])

    def test_title_is_saved_with_the_session_and_restored_on_resume(self):
        folder = self.root / "left_ring" / "repo"
        folder.mkdir(parents=True)
        state = self.root / "state" / "chats" / "left_ring"
        uuid = "0c0ffee0-1234-4abc-8def-0123456789ab"

        def send(name, now, **fields):
            self.send(dict(event(name, cwd=str(folder), **fields), session_id=uuid), now)

        send("SessionStart", 100, source="startup")
        self.assertEqual(state.read_text(), uuid + "\t\n")
        self.tmux("set-option", "-p", "-t", self.pane, hook.TITLE, "Fix flaky test")
        send("PostToolUse", 101, tool_name="Bash")
        self.assertEqual(state.read_text(), uuid + "\tFix flaky test\n")
        send("SessionEnd", 102, reason="exit")
        self.assertEqual(state.read_text(), uuid + "\tFix flaky test\n")

        # A reboot: the pane is new and has no title; resuming brings it back.
        self.tmux("set-option", "-p", "-u", "-t", self.pane, hook.TITLE)
        send("SessionStart", 103, source="resume")
        self.assertEqual(self.evaluate("#{%s}" % hook.TITLE), "Fix flaky test")

        # Another conversation resuming in the pane never gets it.
        self.tmux("set-option", "-p", "-u", "-t", self.pane, hook.TITLE)
        send("SessionEnd", 104, reason="exit")
        other = "11111111-2222-4333-8444-555555555555"
        self.send(dict(event("SessionStart", source="resume", cwd=str(folder)), session_id=other), 105)
        self.assertEqual(self.evaluate("#{%s}" % hook.TITLE), "")
        self.assertEqual(state.read_text(), other + "\t\n")

    def test_no_state_outside_an_environment_or_for_child_agents(self):
        uuid = "0c0ffee0-1234-4abc-8def-0123456789ab"
        self.send(dict(event("SessionStart", source="startup", cwd=str(self.root)), session_id=uuid), 100)
        folder = self.root / "right_pinky"
        folder.mkdir()
        self.send(dict(event("SubagentStart", agent_id="a1", agent_type="Explore", cwd=str(folder)),
                       session_id=uuid), 101)
        self.assertFalse((self.root / "state").exists())

    def test_outside_tmux_or_bad_input_never_fails(self):
        self.assertEqual(hook.main(io.StringIO("{}"), {}, 1), 0)
        stderr = io.StringIO()
        original, sys.stderr = sys.stderr, stderr
        try:
            self.assertEqual(hook.main(io.StringIO("not json"), self.environ, 1), 0)
            self.assertEqual(hook.main(io.StringIO("[]"), self.environ, 1), 0)
        finally:
            sys.stderr = original
        self.assertIn("Digits dashboard hook:", stderr.getvalue())
        self.assertEqual(self.evaluate("#{@env-copilot-state}"), "")

    def test_panes_outside_the_dashboard_session_are_left_alone(self):
        self.tmux("new-session", "-d", "-s", "other", "/bin/sh")
        pane = self.tmux("display-message", "-p", "-t", "other:", "#{pane_id}")
        environ = dict(self.environ, TMUX_PANE=pane)
        payload = io.StringIO(json.dumps(event("SessionStart", source="startup")))
        self.assertEqual(hook.main(payload, environ, 100), 0)
        self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{@env-dashboard-owner}"), "")

    def test_script_runs_as_a_hook_command(self):
        self.assertTrue(os.access(str(HOOK), os.X_OK))
        result = subprocess.run(
            [str(HOOK)], input=json.dumps(event("SessionStart", source="startup")),
            capture_output=True, text=True, env=dict(self.env, **self.environ), timeout=10,
        )
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.evaluate("#{@env-copilot-state}"), "READY")


if __name__ == "__main__":
    unittest.main()
