#!/usr/bin/env python3
"""Report the token usage of one finished Kovan job run.

Read-only helper: it inspects the runner's local session state and prints one
JSON object. It never writes, creates or modifies a file.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys

RUNNERS = ("codex", "opencode", "agy")
TOKEN_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
)
MAX_ERROR_LENGTH = 200
MS_THRESHOLD = 1_000_000_000_000


def _parse_time(value: object) -> datetime | None:
    """Parse an ISO 8601 timestamp with a timezone; return None otherwise."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _from_epoch(value: object) -> datetime | None:
    """Convert an epoch timestamp, in milliseconds or seconds, to UTC."""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    if number >= MS_THRESHOLD:
        number /= 1000.0
    try:
        return datetime.fromtimestamp(number, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _within(moment: datetime | None, start: datetime, end: datetime) -> bool:
    return moment is not None and start <= moment <= end


def _same_directory(left: object, right: Path) -> bool:
    if not isinstance(left, str) or not left:
        return False
    try:
        return os.path.realpath(left) == os.path.realpath(right)
    except (OSError, ValueError):
        return False


def _count(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return 0


def _reported_count(value: object) -> int | None:
    return None if value is None else _count(value)


def _expand_worktree(worktree: str, home: Path) -> Path:
    """Resolve a leading "~" against the job home, not the process HOME."""
    if worktree == "~":
        return home
    if worktree.startswith("~/"):
        return home / worktree[2:]
    return Path(worktree)


def _conversation_id(value: object) -> str | None:
    """Return a conversation id that names one directory under brain/."""
    if not isinstance(value, str) or not value or value in (".", ".."):
        return None
    if any(char in value for char in ("/", "\\", "\x00")):
        return None
    return value


def _usage(input_tokens: object, cached: object, cache_write: object,
           output: object, reasoning: object) -> dict:
    return {
        "input_tokens": _reported_count(input_tokens),
        "cached_input_tokens": _count(cached),
        "cache_write_tokens": _count(cache_write),
        "output_tokens": _reported_count(output),
        "reasoning_tokens": _count(reasoning),
    }


def _codex_session(path: Path) -> tuple[object, datetime | None, dict | None]:
    """Return (cwd, start, last cumulative usage) for one codex rollout file."""
    cwd: object = None
    started: datetime | None = None
    usage: dict | None = None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None, None, None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        if record.get("type") == "session_meta":
            if started is None:
                started = _parse_time(payload.get("timestamp") or record.get("timestamp"))
            if cwd is None:
                cwd = payload.get("cwd")
        elif record.get("type") == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info")
            totals = info.get("total_token_usage") if isinstance(info, dict) else None
            if isinstance(totals, dict):
                usage = totals
    return cwd, started, usage


def _codex_usage(home: Path, worktree: Path, start: datetime, end: datetime) -> list[dict]:
    root = home / ".codex" / "sessions"
    if not root.is_dir():
        return []
    usages = []
    for path in sorted(root.rglob("rollout-*.jsonl")):
        cwd, started, totals = _codex_session(path)
        if not _same_directory(cwd, worktree) or not _within(started, start, end):
            continue
        if totals is None:
            continue
        usages.append(_usage(
            totals.get("input_tokens"),
            totals.get("cached_input_tokens"),
            totals.get("cache_write_input_tokens"),
            totals.get("output_tokens"),
            totals.get("reasoning_output_tokens"),
        ))
    return usages


def _opencode_usage(home: Path, worktree: Path, start: datetime, end: datetime) -> list[dict]:
    path = home / ".local" / "share" / "opencode" / "opencode.db"
    if not path.is_file():
        return []
    # A plain connect would create a missing database file. as_uri percent-encodes
    # "#", "?" and "%" so they cannot truncate the path or drop mode=ro.
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "select directory, tokens_input, tokens_output, tokens_reasoning,"
            " tokens_cache_read, tokens_cache_write, time_created"
            " from session_v2"
        ).fetchall()
    finally:
        connection.close()
    usages = []
    for row in rows:
        directory, tokens_input, tokens_output, reasoning, cache_read, cache_write, created = row
        if not _same_directory(directory, worktree):
            continue
        if not _within(_from_epoch(created), start, end):
            continue
        usages.append(_usage(tokens_input, cache_read, cache_write, tokens_output, reasoning))
    return usages


def _agy_usage(home: Path, worktree: Path, start: datetime, end: datetime) -> list[dict]:
    base = home / ".gemini" / "antigravity-cli"
    cache = base / "cache" / "last_conversations.json"
    if not cache.is_file():
        return []
    try:
        mapping = json.loads(cache.read_text(encoding="utf-8", errors="replace"))
    except ValueError:
        return []
    if not isinstance(mapping, dict):
        return []
    conversation_ids = {
        value for key, value in mapping.items()
        if isinstance(value, str) and value and _same_directory(key, worktree)
    }
    usages = []
    for conversation_id in sorted(conversation_ids):
        if _conversation_id(conversation_id) is None:
            continue
        transcript = (base / "brain" / conversation_id
                      / ".system_generated" / "logs" / "transcript_full.jsonl")
        if not transcript.is_file():
            continue
        started: datetime | None = None
        input_tokens = output = 0
        cached = 0
        matched = False
        try:
            lines = transcript.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            created = _parse_time(record.get("created_at"))
            if created is not None and (started is None or created < started):
                started = created
            if record.get("type") != "PLANNER_RESPONSE":
                continue
            matched = True
            reported_input = _reported_count(record.get("input_tokens"))
            input_tokens = (input_tokens + reported_input
                            if input_tokens is not None and reported_input is not None else None)
            cached += _count(record.get("cache_read_tokens"))
            reported_output = _reported_count(record.get("output_tokens"))
            output = (output + reported_output
                      if output is not None and reported_output is not None else None)
        if not matched or not _within(started, start, end):
            continue
        usages.append({
            "input_tokens": input_tokens,
            "cached_input_tokens": cached,
            "cache_write_tokens": None,
            "output_tokens": output,
            "reasoning_tokens": None,
        })
    return usages


READERS = {
    "codex": _codex_usage,
    "opencode": _opencode_usage,
    "agy": _agy_usage,
}


def _empty_result(runner: str) -> dict:
    result = {"runner": runner, "status": "not_found", "sessions": 0, "error": None}
    for field in TOKEN_FIELDS:
        result[field] = None
    return result


def job_usage(runner: str, worktree: str, start: str, end: str, home: str) -> dict:
    """Sum the token usage of the sessions tied to one job run."""
    result = _empty_result(runner)
    try:
        reader = READERS[runner]
        start_at = _parse_time(start)
        end_at = _parse_time(end)
        if start_at is None or end_at is None:
            raise ValueError("start and end must be ISO 8601 timestamps with a timezone")
        if end_at < start_at:
            raise ValueError("end is before start")
        if not home:
            raise ValueError("home directory is not set")
        home_path = Path(home).expanduser()
        usages = reader(home_path, _expand_worktree(worktree, home_path), start_at, end_at)
        if usages:
            result["status"] = "ok"
            result["sessions"] = len(usages)
            for field in TOKEN_FIELDS:
                values = [entry[field] for entry in usages]
                result[field] = None if any(value is None for value in values) else sum(values)
    except Exception as exc:  # noqa: BLE001 - the helper is fail-safe by contract
        result["status"] = "error"
        for field in TOKEN_FIELDS:
            result[field] = None
        result["error"] = f"{type(exc).__name__}: {exc}"[:MAX_ERROR_LENGTH]
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner", required=True, choices=RUNNERS)
    parser.add_argument("--worktree", required=True, help="job worktree path")
    parser.add_argument("--start", required=True, help="job start, ISO 8601")
    parser.add_argument("--end", required=True, help="job end, ISO 8601")
    parser.add_argument("--home", default=os.environ.get("HOME", ""))
    args = parser.parse_args(argv)
    print(json.dumps(job_usage(args.runner, args.worktree, args.start, args.end, args.home)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
