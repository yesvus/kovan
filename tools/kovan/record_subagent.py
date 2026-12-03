#!/usr/bin/env python3
"""Append one Claude Code subagent job to a Kovan batch outcome file.

Subagents run as executors without `run-job.sh`, so they leave no row in
`outcomes.jsonl` and the window report cannot count them. This tool writes the
same row the shell runner writes for a job it launched itself.
"""

import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import secrets
import sys

OUTCOMES_FILE = "outcomes.jsonl"
# accounting.sh holds this lock across its own read-modify-append of the ledger.
LOCK_FILE = ".outcomes.lock"
# The outcomes run-job.sh records for a finished job.
OUTCOMES = ("pr", "no_change", "failed", "interrupted")
# run-job.sh records the exit code that produced the outcome. A subagent has
# no exit status, so map its outcome to the matching shell value.
EXIT_CODES = {"pr": 0, "no_change": 0, "failed": 1, "interrupted": 130}


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("expected a timestamp string")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError(f"timestamp has no offset: {value}")
    return result.astimezone(timezone.utc)


def isoformat(stamp):
    return stamp.isoformat().replace("+00:00", "Z")


def tier_of(model):
    # A batch-directory copy may lack tiers.py; the tier is informational.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from tiers import tier_for
    except ImportError:
        return None
    return tier_for(model)


def append(directory, row):
    payload = (json.dumps(row) + "\n").encode("utf-8")
    path = directory / OUTCOMES_FILE
    # The newline check and the write must happen inside the same lock the
    # shell writers take, or a locked writer that dies mid-row leaves a
    # fragment that this row is glued to.
    lock = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            size = os.fstat(fd).st_size
            if size > 0:
                last = os.pread(fd, 1, size - 1)
                if last and last != b"\n":
                    payload = b"\n" + payload
            remaining = memoryview(payload)
            while remaining:
                written = os.write(fd, remaining)
                if written <= 0:
                    raise OSError(f"short write to {path}")
                remaining = remaining[written:]
        finally:
            os.close(fd)
    finally:
        # Closing the descriptor releases the flock.
        os.close(lock)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch_dir", type=Path)
    parser.add_argument("--model", required=True)
    parser.add_argument("--issue", required=True, type=int)
    parser.add_argument("--started", required=True, metavar="ISO")
    parser.add_argument("--finished", required=True, metavar="ISO")
    parser.add_argument("--outcome", required=True, help=f"one of: {', '.join(OUTCOMES)}")
    parser.add_argument("--pr", metavar="URL")
    parser.add_argument("--repo", default="yesvus/ops", metavar="OWNER/NAME")
    parser.add_argument("--job", metavar="ID")
    args = parser.parse_args(argv)

    try:
        if args.outcome not in OUTCOMES:
            raise ValueError(f"--outcome must be one of: {', '.join(OUTCOMES)}")
        if args.issue < 1:
            raise ValueError("--issue must be a positive integer")
        model = args.model.strip()
        if not model:
            raise ValueError("--model must not be empty")
        repo = args.repo.strip()
        if not repo:
            raise ValueError("--repo must not be empty")
        started = timestamp(args.started)
        finished = timestamp(args.finished)
        if finished < started:
            raise ValueError("--finished is before --started")
        job = (args.job or "").strip() or (
            f"claude-{args.issue}-{started.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(3)}"
        )
        if not args.batch_dir.is_dir():
            raise ValueError(f"batch directory does not exist: {args.batch_dir}")
        row = {
            "job": job,
            "issue": str(args.issue),
            "repo": repo,
            "runner": "claude",
            "model": model,
            "outcome": args.outcome,
            "stage": "author",
            "started_at": isoformat(started),
            "finished_at": isoformat(finished),
            "wall_seconds": int((finished - started).total_seconds()),
            "pr": args.pr or None,
            "exit_code": EXIT_CODES[args.outcome],
            "tier": tier_of(model),
            "tokens_in": None,
            "tokens_out": None,
            "tokens_reason": "not_reported",
        }
        append(args.batch_dir, row)
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
