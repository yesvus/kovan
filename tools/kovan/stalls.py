"""Idle thresholds and activity snapshots for Kovan runs."""

import os
import re

from .routing import Refused

NANOSECONDS = 1_000_000_000
STALL_EVENT = re.compile(r"stalled (job|fix=[a-z0-9][a-z0-9-]{0,30}) idle_seconds=([0-9]+) activity_ns=([0-9]+)$")
FIX_STATUS = re.compile(r"(?:queued$|start |end |pushed |no-commit$|FAIL |WARN )")


def stall_threshold(override=None):
    if override is None:
        try:
            override = int(os.environ.get("KOVAN_STALL_SECONDS", "900"))
        except ValueError:
            pass
    if type(override) is not int or not 60 <= override <= 86400:
        raise Refused("stall_seconds must be an integer from 60 to 86400")
    return override


def spec_mtime(path, fix_name, open_regular):
    """Return the spec file mtime used as an idle baseline, not as activity."""
    name = "scope.md" if fix_name is None else f"{fix_name}.md"
    try:
        with open_regular(path / name, os.O_RDONLY, "r") as file:
            return os.fstat(file.fileno()).st_mtime_ns
    except FileNotFoundError:
        return None


def activity_mtime(path, fix_name, events, attempt, open_regular, parse_time):
    if fix_name is None:
        files = ("status", "claim.log", "setup.log", "log.txt", "author.out",
                 "summary.md", "push.log", "pr.log", "report.log")
        newest = None
    else:
        files = tuple(f"{fix_name}.{suffix}" for suffix in
                      ("out", "log", "summary", "push.log", "pid", "patch"))
        # Fixes share status and events.log. Use only this round's status
        # timestamps, since either file's mtime can reflect unrelated writes.
        newest = None
        for line in events:
            parts = line.split(maxsplit=3)
            if len(parts) == 4 and parts[2] == fix_name and FIX_STATUS.match(parts[3]):
                stamp = parse_time(parts[0])
                if attempt is not None and stamp is not None and stamp >= attempt:
                    newest = max(newest or 0, int(stamp.timestamp() * NANOSECONDS))
    for name in files:
        try:
            with open_regular(path / name, os.O_RDONLY, "r") as file:
                mtime = os.fstat(file.fileno()).st_mtime_ns
        except FileNotFoundError:
            continue
        newest = mtime if newest is None else max(newest, mtime)
    return newest
