"""Offline tests for the per-job Kovan token usage helper."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parents[1] / "tools/kovan/job_usage.py"
SPEC = importlib.util.spec_from_file_location("kovan_job_usage", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
job_usage_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(job_usage_module)

START = "2026-11-28T10:00:00Z"
END = "2026-11-28T10:30:00Z"


def _write(path: Path, lines: list[object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines)
    path.write_text(body + "\n", encoding="utf-8")


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _codex_session(cwd: str, started: str, totals: dict | None) -> list[object]:
    lines: list[object] = [
        {"timestamp": started, "type": "session_meta",
         "payload": {"cwd": cwd, "timestamp": started}},
        {"timestamp": started, "type": "event_msg",
         "payload": {"type": "agent_message", "message": "working"}},
    ]
    if totals is not None:
        lines.append({"timestamp": started, "type": "event_msg",
                      "payload": {"type": "token_count", "info": {"total_token_usage": totals}}})
    return lines


def _totals(**overrides: int) -> dict:
    values = {
        "input_tokens": 1000,
        "cached_input_tokens": 400,
        "cache_write_input_tokens": 0,
        "output_tokens": 50,
        "reasoning_output_tokens": 10,
        "total_tokens": 1050,
    }
    values.update(overrides)
    return values


def _opencode_database(home: Path, rows: list[tuple],
                       time_created_type: str = "integer") -> Path:
    path = home / ".local/share/opencode/opencode.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute(
        "create table session_v2 (id text primary key, directory text not null,"
        " tokens_input integer, tokens_output integer, tokens_reasoning integer,"
        " tokens_cache_read integer, tokens_cache_write integer,"
        f" time_created {time_created_type} not null)"
    )
    connection.executemany(
        "insert into session_v2 (id, directory, tokens_input, tokens_output,"
        " tokens_reasoning, tokens_cache_read, tokens_cache_write, time_created)"
        " values (?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    connection.commit()
    connection.close()
    return path


class CodexUsageTests(unittest.TestCase):
    def test_sums_last_token_count_of_matching_session_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            worktree = Path(tmp) / "job" / "wt"
            sessions = home / ".codex/sessions/2026/11/28"
            _write(
                sessions / "rollout-inside.jsonl",
                _codex_session(str(worktree), "2026-11-28T10:01:00Z", _totals(input_tokens=300))
                + [{"timestamp": "2026-11-28T10:05:00Z", "type": "event_msg",
                    "payload": {"type": "token_count",
                                "info": {"total_token_usage": _totals(input_tokens=1500,
                                                                      output_tokens=70)}}}],
            )
            _write(
                sessions / "rollout-before.jsonl",
                _codex_session(str(worktree), "2026-11-28T09:00:00Z", _totals(input_tokens=9000)),
            )
            _write(
                sessions / "rollout-elsewhere.jsonl",
                _codex_session(str(Path(tmp) / "other"), "2026-11-28T10:02:00Z",
                               _totals(input_tokens=7000)),
            )
            result = job_usage_module.job_usage(
                "codex", str(worktree), START, END, str(home))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sessions"], 1)
        self.assertEqual(result["input_tokens"], 1500)
        self.assertEqual(result["cached_input_tokens"], 400)
        self.assertEqual(result["cache_write_tokens"], 0)
        self.assertEqual(result["output_tokens"], 70)
        self.assertEqual(result["reasoning_tokens"], 10)
        self.assertIsNone(result["error"])

    def test_malformed_lines_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            worktree = Path(tmp) / "job" / "wt"
            path = home / ".codex/sessions/2026/11/28/rollout-mixed.jsonl"
            lines = _codex_session(str(worktree), "2026-11-28T10:01:00Z", _totals())
            lines.insert(1, "{not json")
            lines.append("[]")
            _write(path, lines)
            result = job_usage_module.job_usage(
                "codex", str(worktree), START, END, str(home))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["input_tokens"], 1000)

    def test_infinite_token_count_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            worktree = Path(tmp) / "job" / "wt"
            sessions = home / ".codex/sessions/2026/11/28"
            _write(
                sessions / "rollout-infinite.jsonl",
                _codex_session(str(worktree), "2026-11-28T10:01:00Z",
                               _totals(input_tokens=float("inf"))),
            )
            _write(
                sessions / "rollout-normal.jsonl",
                _codex_session(str(worktree), "2026-11-28T10:02:00Z",
                               _totals(input_tokens=300, cached_input_tokens=100,
                                       output_tokens=20, reasoning_output_tokens=0)),
            )
            raw = (sessions / "rollout-infinite.jsonl").read_text(encoding="utf-8")
            result = job_usage_module.job_usage(
                "codex", str(worktree), START, END, str(home))

        # json.loads accepts the bare Infinity token, so the reader must too.
        self.assertIn('"input_tokens": Infinity', raw)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sessions"], 2)
        self.assertEqual(result["input_tokens"], 300)
        self.assertEqual(result["cached_input_tokens"], 500)
        self.assertEqual(result["cache_write_tokens"], 0)
        self.assertEqual(result["output_tokens"], 70)
        self.assertEqual(result["reasoning_tokens"], 10)
        self.assertIsNone(result["error"])

    def test_missing_sessions_directory_is_not_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            result = job_usage_module.job_usage(
                "codex", str(Path(tmp) / "job" / "wt"), START, END, str(home))

        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["sessions"], 0)
        self.assertIsNone(result["input_tokens"])

    def test_tilde_worktree_matches_expanded_session_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            worktree = home / "jobs" / "x" / "wt"
            sessions = home / ".codex/sessions/2026/11/28"
            _write(
                sessions / "rollout-tilde.jsonl",
                _codex_session(str(worktree), "2026-11-28T10:01:00Z", _totals()),
            )
            result = job_usage_module.job_usage(
                "codex", "~/jobs/x/wt", START, END, str(home))
            with mock.patch.dict(os.environ, {"HOME": str(Path(tmp) / "elsewhere")}):
                patched = job_usage_module.job_usage(
                    "codex", "~/jobs/x/wt", START, END, str(home))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sessions"], 1)
        self.assertEqual(result["input_tokens"], 1000)
        self.assertIsNone(result["error"])
        self.assertEqual(patched, result)

    def test_nul_in_session_cwd_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            worktree = Path(tmp) / "job" / "wt"
            sessions = home / ".codex/sessions/2026/11/28"
            _write(
                sessions / "rollout-nul.jsonl",
                _codex_session(str(worktree) + "\u0000", "2026-11-28T10:01:00Z",
                               _totals(input_tokens=9000)),
            )
            _write(
                sessions / "rollout-valid.jsonl",
                _codex_session(str(worktree), "2026-11-28T10:02:00Z", _totals()),
            )
            result = job_usage_module.job_usage(
                "codex", str(worktree), START, END, str(home))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sessions"], 1)
        self.assertEqual(result["input_tokens"], 1000)
        self.assertIsNone(result["error"])


class OpencodeUsageTests(unittest.TestCase):
    def test_counts_matching_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            worktree = Path(tmp) / "job" / "wt"
            created = 1_795_860_001_000  # 2026-11-28T10:00:01Z
            _opencode_database(home, [
                ("ses_inside", str(worktree), 2000, 300, 40, 800, 0, created),
                ("ses_old", str(worktree), 8000, 900, 90, 900, 0, created - 3_600_000),
                ("ses_other", str(Path(tmp) / "other"), 7000, 700, 70, 700, 0, created),
            ])
            result = job_usage_module.job_usage(
                "opencode", str(worktree), START, END, str(home))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sessions"], 1)
        self.assertEqual(result["input_tokens"], 2000)
        self.assertEqual(result["cached_input_tokens"], 800)
        self.assertEqual(result["output_tokens"], 300)
        self.assertEqual(result["reasoning_tokens"], 40)

    def test_home_path_with_uri_metacharacters_creates_no_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # "?" starts a URI query, "#" a fragment and "%41" is decoded, so an
            # unencoded path can lose mode=ro and point somewhere else entirely.
            home = root / "ho#me?x%41"
            worktree = root / "job" / "wt"
            created = 1_795_860_001_000  # 2026-11-28T10:00:01Z
            _opencode_database(home, [
                ("ses_inside", str(worktree), 2000, 300, 40, 800, 0, created),
            ])
            before = sorted(entry.relative_to(root) for entry in root.rglob("*"))
            result = job_usage_module.job_usage(
                "opencode", str(worktree), START, END, str(home))
            after = sorted(entry.relative_to(root) for entry in root.rglob("*"))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sessions"], 1)
        self.assertEqual(result["input_tokens"], 2000)
        self.assertEqual(after, before)

    def test_unrepresentable_text_timestamp_is_not_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            worktree = Path(tmp) / "job" / "wt"
            _opencode_database(home, [
                ("ses_huge", str(worktree), 2000, 300, 40, 800, 0, str(10 ** 400)),
            ], time_created_type="text")
            result = job_usage_module.job_usage(
                "opencode", str(worktree), START, END, str(home))
            # sqlite3 hands an oversized numeric value back as REAL inf, so the
            # int path that overflowed float() is only reachable directly.
            huge_int = job_usage_module._from_epoch(10 ** 400)

        self.assertIsNone(huge_int)
        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["sessions"], 0)
        self.assertIsNone(result["input_tokens"])
        self.assertIsNone(result["error"])

    def test_missing_database_is_not_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            path = home / ".local/share/opencode/opencode.db"
            result = job_usage_module.job_usage(
                "opencode", str(Path(tmp) / "job" / "wt"), START, END, str(home))
            self.assertFalse(path.exists())

        self.assertEqual(result["status"], "not_found")
        self.assertIsNone(result["input_tokens"])


class AgyUsageTests(unittest.TestCase):
    def test_sums_planner_responses_of_mapped_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            worktree = Path(tmp) / "job" / "wt"
            transcript = (home / ".gemini/antigravity-cli/brain/conv-1"
                          / ".system_generated/logs/transcript_full.jsonl")
            _write(transcript, [
                {"type": "USER_INPUT", "created_at": "2026-11-28T10:00:05Z",
                 "input_tokens": 99999},
                {"type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:00:10Z",
                 "input_tokens": 1200, "cache_read_tokens": 300, "output_tokens": 20},
                {"type": "GENERIC", "created_at": "2026-11-28T10:00:12Z",
                 "input_tokens": 5000, "output_tokens": 5000},
                {"type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:02:00Z",
                 "input_tokens": 800, "cache_read_tokens": 100, "output_tokens": 30},
            ])
            _write_json(home / ".gemini/antigravity-cli/cache/last_conversations.json",
                        {str(worktree): "conv-1", str(Path(tmp) / "other"): "conv-2"})
            result = job_usage_module.job_usage(
                "agy", str(worktree), START, END, str(home))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sessions"], 1)
        self.assertEqual(result["input_tokens"], 2000)
        self.assertEqual(result["cached_input_tokens"], 400)
        self.assertEqual(result["output_tokens"], 50)
        self.assertIsNone(result["cache_write_tokens"])
        self.assertIsNone(result["reasoning_tokens"])

    def test_conversation_started_outside_window_is_excluded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            worktree = Path(tmp) / "job" / "wt"
            transcript = (home / ".gemini/antigravity-cli/brain/conv-1"
                          / ".system_generated/logs/transcript_full.jsonl")
            _write(transcript, [
                {"type": "USER_INPUT", "created_at": "2026-11-28T09:00:00Z"},
                {"type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:00:10Z",
                 "input_tokens": 1200, "cache_read_tokens": 0, "output_tokens": 20},
            ])
            _write_json(home / ".gemini/antigravity-cli/cache/last_conversations.json",
                        {str(worktree): "conv-1"})
            result = job_usage_module.job_usage(
                "agy", str(worktree), START, END, str(home))

        self.assertEqual(result["status"], "not_found")
        self.assertIsNone(result["input_tokens"])

    def test_parent_relative_conversation_id_is_not_counted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            worktree = Path(tmp) / "job" / "wt"
            base = home / ".gemini/antigravity-cli"
            (base / "brain").mkdir(parents=True)
            transcript = (base / "escape"
                          / ".system_generated/logs/transcript_full.jsonl")
            _write(transcript, [
                {"type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:00:10Z",
                 "input_tokens": 1200, "cache_read_tokens": 300, "output_tokens": 20},
            ])
            _write_json(base / "cache/last_conversations.json",
                        {str(worktree): "../escape"})
            result = job_usage_module.job_usage(
                "agy", str(worktree), START, END, str(home))

        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["sessions"], 0)
        self.assertIsNone(result["input_tokens"])
        self.assertIsNone(result["error"])

    def test_absolute_conversation_id_is_not_counted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            worktree = Path(tmp) / "job" / "wt"
            escape = Path(tmp) / "escape"
            transcript = escape / ".system_generated/logs/transcript_full.jsonl"
            _write(transcript, [
                {"type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:00:10Z",
                 "input_tokens": 1200, "cache_read_tokens": 300, "output_tokens": 20},
            ])
            _write_json(home / ".gemini/antigravity-cli/cache/last_conversations.json",
                        {str(worktree): str(escape)})
            result = job_usage_module.job_usage(
                "agy", str(worktree), START, END, str(home))

        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["sessions"], 0)
        self.assertIsNone(result["input_tokens"])
        self.assertIsNone(result["error"])


class CliTests(unittest.TestCase):
    def test_cli_prints_json_and_exits_zero_on_empty_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            completed = subprocess.run(
                [sys.executable, str(MODULE_PATH), "--runner", "codex",
                 "--worktree", str(Path(tmp) / "job" / "wt"),
                 "--start", START, "--end", END, "--home", str(home)],
                capture_output=True, text=True, check=False,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["runner"], "codex")
        self.assertEqual(payload["status"], "not_found")
        self.assertEqual(payload["sessions"], 0)

    def test_bad_window_is_reported_as_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            result = job_usage_module.job_usage(
                "codex", str(Path(tmp) / "job" / "wt"), END, START, str(home))

        self.assertEqual(result["status"], "error")
        self.assertIsNone(result["input_tokens"])
        self.assertIn("end is before start", result["error"])


if __name__ == "__main__":
    unittest.main()
