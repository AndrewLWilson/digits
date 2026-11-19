#!/usr/bin/env python3
"""List chat recaps from the Digits recap ledger, read-only.

The Claude Code dashboard hook writes one Markdown record per chat to
``$DIGITS_RECAPS_DIR`` (default ``~/.local/share/digits/recaps``) as
``YYYY/MM/DD/<environment>--<session>.md``: front matter with JSON-encoded
values, then the recap. This helper prints the records whose chat overlaps a
window, oldest first, as JSON, for ``/digits:standup-update``.

    recaps.py list --since 2026-11-16 [--until 2026-11-20] [--root DIR]

``--since`` and ``--until`` are local dates; ``--until`` covers the whole day.
"""

import argparse
import datetime
import json
import os
import re
import sys

RECAPS_VARIABLE = "DIGITS_RECAPS_DIR"
DEFAULT_RECAPS = "~/.local/share/digits/recaps"
FIELD = re.compile(r"^([a-z_]+): (.*)$")
DATED = re.compile(r"^\d{4}/\d{2}/\d{2}$")


def parse_record(text):
    """Front-matter fields and body of one record, or None when malformed."""
    lines = text.split("\n")
    if not lines or lines[0] != "---":
        return None
    fields = {}
    for index, line in enumerate(lines[1:], start=1):
        if line == "---":
            body = "\n".join(lines[index + 1:]).strip()
            return dict(fields, body=body)
        match = FIELD.match(line)
        if not match:
            return None
        try:
            value = json.loads(match.group(2))
        except ValueError:
            return None
        fields[match.group(1)] = value if isinstance(value, str) else str(value)
    return None


def _day(value):
    return datetime.datetime.strptime(value, "%Y-%m-%d").date()


def _local_date(stamp):
    """Local date of an ISO timestamp (``Z`` or offset), or None."""
    if not stamp:
        return None
    stamp = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", stamp.replace("Z", "+00:00"))  # Python 3.9
    try:
        moment = datetime.datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone()
    return moment.date()


def list_records(root, since, until=None):
    """Records whose chat ran on or after ``since`` and started by ``until``."""
    items = []
    if not os.path.isdir(root):
        return items
    for folder, _dirs, files in os.walk(root):
        relative = os.path.relpath(folder, root).replace(os.sep, "/")
        if not DATED.match(relative):
            continue
        filed = datetime.date(*map(int, relative.split("/")))
        if until and filed > until:
            continue  # filed by start date: started after the window
        for name in sorted(files):
            if not name.endswith(".md"):
                continue
            path = os.path.join(folder, name)
            try:
                with open(path, encoding="utf-8") as handle:
                    record = parse_record(handle.read())
            except (OSError, UnicodeDecodeError):
                record = None
            if record is None:
                items.append({"path": path, "error": "unreadable record"})
                continue
            ended = _local_date(record.get("ended")) or filed
            if ended < since:
                continue
            record["path"] = path
            items.append(record)
    items.sort(key=lambda item: (item.get("started") or "", item["path"]))
    return items


def main(argv=None):
    parser = argparse.ArgumentParser(description="List Digits chat recaps in a window (read-only).")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="records overlapping a window, as JSON")
    listing.add_argument("--since", required=True, type=_day, help="first local date (YYYY-MM-DD)")
    listing.add_argument("--until", type=_day, help="last local date (YYYY-MM-DD), whole day")
    listing.add_argument("--root", help="ledger folder (default: $%s or %s)" % (RECAPS_VARIABLE, DEFAULT_RECAPS))
    args = parser.parse_args(argv)
    root = os.path.expanduser(args.root or os.environ.get(RECAPS_VARIABLE) or DEFAULT_RECAPS)
    items = list_records(root, args.since, args.until)
    json.dump({"root": root, "since": str(args.since), "until": str(args.until or ""),
               "items": items}, sys.stdout, indent=1, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
