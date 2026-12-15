"""Tests for claude/bin/digits-title, the chat title command (spec 10 section 5a.4)."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "claude" / "bin" / "digits-title"
OPTION = "@env-chat-title"


class DigitsTitleTests(unittest.TestCase):
    """Arguments handed to a stand-in tmux."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        # A stand-in for tmux: display-message answers with $FAKE_PANE (for a
        # pane id) or $FAKE_INFO; anything else prints each argument on its own line.
        fake = self.bin / "tmux"
        fake.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = display-message ]; then\n'
            '    for a in "$@"; do last=$a; done\n'
            '    if [ "$last" = "#{pane_id}" ]; then printf "%s\\n" "$FAKE_PANE"; exit 0; fi\n'
            '    printf "%s\\n" "$FAKE_INFO"; exit 0\n'
            'fi\n'
            'for a in "$@"; do printf "%s\\n" "$a"; done\n'
        )
        fake.chmod(0o755)
        self.state = self.tmp / "state"

    def run_title(self, *args, **env):
        environ = {"PATH": "{}:/usr/bin:/bin".format(self.bin), "HOME": str(self.tmp),
                   "DIGITS_STATE_DIR": str(self.state), "FAKE_PANE": "%3", "FAKE_INFO": "",
                   "TMUX": "/tmp/fake.sock,1,0", "TMUX_PANE": "%7"}
        environ.update(env)
        result = subprocess.run(["/bin/sh", str(SCRIPT)] + list(args), env=environ,
                                capture_output=True, text=True, timeout=10)
        return result.returncode, result.stdout.splitlines(), result.stderr

    def title_for(self, *args):
        code, argv, err = self.run_title(*args)
        self.assertEqual(code, 0, err)
        self.assertEqual(argv[:5], ["set-option", "-p", "-t", "%7", OPTION], argv)
        self.assertEqual(len(argv), 6, argv)
        return argv[5]

    def test_sets_the_pane_option(self):
        self.assertEqual(self.title_for("Fix flaky login test"), "Fix flaky login test")
        self.assertEqual(self.title_for("Fix", "flaky", "test"), "Fix flaky test")
        self.assertEqual(self.title_for("-n starts with a dash"), "-n starts with a dash")

    def test_sanitising(self):
        cases = {
            "  Fix\tflaky\n\n test  ": "Fix flaky test",
            "Bell\aand\x1b[31mescape\x7f": "Belland[31mescape",
            "Style #[fg=red]injection #[bg=blue]": "Style # [fg=red]injection # [bg=blue]",
            "C1\u0085control\u009b done": "C1control done",
            "Café — résumé ✓": "Café — résumé ✓",
            "#{pane_id} and #(date)": "#{pane_id} and #(date)",
        }
        for text, expected in cases.items():
            self.assertEqual(self.title_for(text), expected, repr(text))

    def test_cap_at_sixty_characters(self):
        self.assertEqual(self.title_for("a" * 60), "a" * 60)
        self.assertEqual(self.title_for("b" * 61), "b" * 60)
        # Characters, not bytes: multibyte text is never cut mid-character.
        self.assertEqual(self.title_for("é" * 70), "é" * 60)
        self.assertEqual(self.title_for("✓" * 61), "✓" * 60)
        # A cut that ends on a space leaves no trailing space.
        self.assertEqual(self.title_for("x" * 59 + " tail"), "x" * 59)

    def test_no_argument_or_empty_clears(self):
        for args in ((), ("",), ("  \t ",), ("\x01\x02",)):
            code, argv, err = self.run_title(*args)
            self.assertEqual(code, 0, err)
            self.assertEqual(argv, ["set-option", "-p", "-u", "-t", "%7", OPTION], args)

    def test_outside_tmux_prints_a_note(self):
        for env in ({"TMUX": ""}, {"TMUX_PANE": ""}):
            code, argv, err = self.run_title("Some title", **env)
            self.assertEqual(code, 0, err)
            self.assertEqual(len(argv), 1, argv)
            self.assertIn("not inside tmux", argv[0])

    def test_env_targets_that_window(self):
        for name in ("left-ring", "Left Ring", "left_ring", " LEFT-RING "):
            code, argv, err = self.run_title("--env", name, "Docs", "run", TMUX="", TMUX_PANE="")
            self.assertEqual((code, err), (0, ""), name)
            self.assertEqual(argv, ["set-option", "-p", "-t", "%3", OPTION, "Docs run"], name)
        code, argv, err = self.run_title("--env", "right-pinky", TMUX="", TMUX_PANE="")
        self.assertEqual(argv, ["set-option", "-p", "-u", "-t", "%3", OPTION])

    def test_env_errors(self):
        code, argv, err = self.run_title("--env", "thumb", "Docs")
        self.assertEqual((code, argv), (2, []))
        self.assertIn("unknown environment; use one of: left-pinky", err)
        code, argv, err = self.run_title("--env")
        self.assertEqual((code, argv), (2, []))
        self.assertIn("--env needs an environment name", err)

    def test_title_is_saved_for_a_claude_chat_in_the_ten_windows(self):
        uuid = "0c0ffee0-1234-4abc-8def-0123456789ab"
        saved = self.state / "chats" / "left_ring"
        code, _argv, err = self.run_title("Fix  flaky test", FAKE_INFO="ai-agents\t2\t" + uuid)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(saved.read_text(), uuid + "\tFix flaky test\n")
        self.run_title(FAKE_INFO="ai-agents\t2\t" + uuid)
        self.assertEqual(saved.read_text(), uuid + "\t\n")
        self.run_title("Ten", FAKE_INFO="ai-agents\t10\t" + uuid)
        self.assertEqual((self.state / "chats" / "right_pinky").read_text(), uuid + "\tTen\n")
        for info in ("other\t2\t" + uuid, "ai-agents\t11\t" + uuid, "ai-agents\t0\t" + uuid,
                     "ai-agents\t3\t4242", "ai-agents\t3\t", "ai-agents\t3\t" + uuid.upper(),
                     "ai-agents\t3\t../../" + uuid[6:]):
            code, _argv, err = self.run_title("Nope", FAKE_INFO=info)
            self.assertEqual((code, err), (0, ""), info)
        self.assertEqual(sorted(p.name for p in (self.state / "chats").iterdir()),
                         ["left_ring", "right_pinky"])

    def test_executable(self):
        self.assertEqual(SCRIPT.stat().st_mode & 0o777, 0o755)


@unittest.skipUnless(shutil.which("tmux"), "tmux is required")
class DigitsTitleTmuxTests(unittest.TestCase):
    """Set and clear against an isolated tmux server."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="digits-title-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.socket = str(self.root / "tmux.sock")
        self.env = dict(os.environ, HOME=str(self.root), TMUX="")
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "ai-agents", "/bin/sh")
        self.addCleanup(subprocess.run, ["tmux", "-S", self.socket, "kill-server"],
                        capture_output=True, env=self.env)
        self.pane = self.tmux("display-message", "-p", "-t", "ai-agents:", "#{pane_id}")

    def tmux(self, *args):
        result = subprocess.run(["tmux", "-S", self.socket, *args], capture_output=True,
                                text=True, env=self.env, stdin=subprocess.DEVNULL, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def run_title(self, *args):
        env = dict(self.env, TMUX="{},1,0".format(self.socket), TMUX_PANE=self.pane)
        result = subprocess.run(["/bin/sh", str(SCRIPT)] + list(args), env=env,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def title(self):
        return self.tmux("display-message", "-p", "-t", self.pane, "#{%s}" % OPTION)

    def test_set_and_clear(self):
        self.run_title("Fix #[fg=red] flaky   test")
        self.assertEqual(self.title(), "Fix # [fg=red] flaky test")
        self.run_title("Ship the release")
        self.assertEqual(self.title(), "Ship the release")
        self.run_title()
        self.assertEqual(self.title(), "")
        self.assertNotIn(OPTION, self.tmux("show-options", "-p", "-t", self.pane))
        self.run_title("Again")
        self.run_title("")
        self.assertEqual(self.title(), "")
        self.run_title()  # clearing an unset title is harmless


if __name__ == "__main__":
    unittest.main()
