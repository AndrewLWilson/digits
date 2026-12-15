"""Tests for plugin/skills/standup-update/recaps.py on an invented ledger."""

import datetime
import io
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "plugin" / "skills" / "standup-update" / "recaps.py"


def load():
    spec = importlib.util.spec_from_file_location("digits_recaps", str(HELPER))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


recaps = load()


def record(**fields):
    body = fields.pop("body", "- Did a thing")
    lines = ["---"] + ["{}: {}".format(key, json.dumps(value)) for key, value in fields.items()]
    return "\n".join(lines + ["---", "", body, ""])


class RecapsTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="digits-recaps-test-")
        self.addCleanup(shutil.rmtree, self.root, True)

    def put(self, date, name, text):
        folder = os.path.join(self.root, *date.split("-"))
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_parse_record(self):
        parsed = recaps.parse_record(record(session="s1", title="Fix: \"quoted\"", recap="full", body="- A\n- B"))
        self.assertEqual(parsed, {"session": "s1", "title": 'Fix: "quoted"', "recap": "full", "body": "- A\n- B"})
        self.assertIsNone(recaps.parse_record("no front matter"))
        self.assertIsNone(recaps.parse_record("---\nsession: not-json\n---\n"))
        self.assertIsNone(recaps.parse_record("---\nsession: \"s\"\n"))

    def test_window_uses_start_folder_and_end_time(self):
        self.put("2026-11-13", "left-ring--old.md", record(session="old", started="2026-11-13T10:00:00Z",
                                                           ended="2026-11-13T18:00:00+0000"))
        long_path = self.put("2026-11-13", "left-ring--long.md", record(
            session="long", started="2026-11-13T09:00:00Z", ended="2026-11-17T12:00:00+0000"))
        self.put("2026-11-18", "left-pinky--mid.md", record(session="mid", started="2026-11-18T09:00:00Z",
                                                            ended="2026-11-18T10:00:00+0000"))
        self.put("2026-11-21", "left-pinky--late.md", record(session="late", started="2026-11-21T09:00:00Z",
                                                             ended="2026-11-21T10:00:00+0000"))
        self.put("2026-11-18", "notes.txt", "ignored")
        os.makedirs(os.path.join(self.root, "misc"))
        with open(os.path.join(self.root, "misc", "x.md"), "w") as handle:
            handle.write(record(session="stray"))
        items = recaps.list_records(self.root, datetime.date(2026, 11, 16), datetime.date(2026, 11, 20))
        self.assertEqual([item["session"] for item in items], ["long", "mid"])
        self.assertEqual(items[0]["path"], long_path)
        open_ended = recaps.list_records(self.root, datetime.date(2026, 11, 16))
        self.assertEqual([item["session"] for item in open_ended], ["long", "mid", "late"])

    def test_unreadable_records_are_reported_not_dropped(self):
        path = self.put("2026-11-18", "left-pinky--bad.md", "garbage")
        items = recaps.list_records(self.root, datetime.date(2026, 11, 18))
        self.assertEqual(items, [{"path": path, "error": "unreadable record"}])

    def test_missing_root_lists_nothing(self):
        self.assertEqual(recaps.list_records(os.path.join(self.root, "absent"), datetime.date(2026, 1, 1)), [])

    def test_command_line_reads_the_environment_root(self):
        self.put("2026-11-18", "left-pinky--s.md", record(session="s", started="2026-11-18T09:00:00Z",
                                                          ended="2026-11-18T10:00:00+0000"))
        result = subprocess.run(
            [sys.executable, str(HELPER), "list", "--since", "2026-11-18"],
            env=dict(os.environ, DIGITS_RECAPS_DIR=self.root), capture_output=True, text=True, check=True,
        )
        output = json.loads(result.stdout)
        self.assertEqual((output["root"], output["since"], output["until"]), (self.root, "2026-11-18", ""))
        self.assertEqual([item["session"] for item in output["items"]], ["s"])
        bad = subprocess.run([sys.executable, str(HELPER), "list", "--since", "18/11"], capture_output=True)
        self.assertEqual(bad.returncode, 2)


if __name__ == "__main__":
    unittest.main()
