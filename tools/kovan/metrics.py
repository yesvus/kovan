#!/usr/bin/env python3
"""Prometheus exporter for Kovan batch dispatch records."""
from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import stat
import sys
import threading
import time
from urllib.parse import urlsplit

DEFAULT_JOBS_ROOT = "/workspace/jobs"
DEFAULT_ADDR = "127.0.0.1"
DEFAULT_PORT = 9477
MAX_LABEL_LENGTH = 100
# An oversized file is skipped rather than read into memory.
MAX_FILE_BYTES = 8 * 1024 * 1024
# A single scrape reads at most this many file bytes in total.
MAX_TOTAL_BYTES = 64 * 1024 * 1024
# A single scrape examines at most this many directory entries.
MAX_ENTRIES = 20000
# run-job.sh times out after 100m (run-fix.sh defaults to 30m); a non-terminal
# status file older than 2h (100m + 20m margin) is treated as abandoned.
MAX_RUNNING_AGE_SECONDS = 7200
TERMINAL_STATUS_MARKERS = (
    " DONE ",
    " SKIP ",
    " FAIL ",
    " pushed ",
    " no-commit ",
    " dirty-worktree ",
)
OUTCOME_LABEL_FIELDS = ("runner", "model", "outcome", "stage")
PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def _escape_label(value: str) -> str:
    return (
        value[:MAX_LABEL_LENGTH]
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
    )


def _format_number(value: float) -> str:
    formatted = f"{value:.6f}".rstrip("0").rstrip(".")
    return formatted if formatted and formatted != "-0" else "0"


def _parse_timestamp(value: object) -> float | None:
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
    epoch = parsed.timestamp()
    return epoch if math.isfinite(epoch) else None


def _is_terminal_status(line: str) -> bool:
    padded = f" {line.strip()} "
    return any(marker in padded for marker in TERMINAL_STATUS_MARKERS)


def _last_state_line(status_lines: list[str]) -> str | None:
    for line in reversed(status_lines):
        if " WARN " not in f" {line.strip()} ":
            return line
    return None


def _read_regular_bytes_counted(
    dir_fd: int, name: str, *, budget: int | None = None
) -> tuple[bytes | None, bool, int, bool]:
    """Read a regular file under dir_fd without following symlinks.

    Returns (data, had_error, bytes_read, over_budget). A missing file returns
    (None, False, 0, False). Symlinks, non-regular files, unreadable files, and
    files larger than MAX_FILE_BYTES return (None, True, ..., False). A file
    whose recorded size already exceeds MAX_FILE_BYTES is rejected before any
    read; one that grows or is misreported is read up to MAX_FILE_BYTES + 1
    bytes, and those bytes are still reported so that the scan budget covers
    the work done.

    When budget is given, it caps the bytes this read may consume in the
    current scrape: the read limit becomes min(MAX_FILE_BYTES, budget). A file
    whose recorded size already exceeds the remaining budget returns
    (None, False, 0, True) without being opened, and a read that turns out
    larger than the budget returns its actual byte count with over_budget set.
    """
    limit = MAX_FILE_BYTES if budget is None else min(MAX_FILE_BYTES, max(budget, 0))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None, False, 0, False
    except OSError:
        return None, True, 0, False

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, True, 0, False
        if st.st_size > MAX_FILE_BYTES:
            return None, True, 0, False
        if budget is not None and st.st_size > budget:
            return None, False, 0, True
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(limit + 1)
        if len(data) > limit:
            if limit == MAX_FILE_BYTES:
                return None, True, len(data), False
            return None, False, len(data), True
        return data, False, len(data), False
    except OSError:
        return None, True, 0, False
    finally:
        if fd >= 0:
            os.close(fd)


def _read_regular_bytes(dir_fd: int, name: str) -> tuple[bytes | None, bool]:
    """Read a regular file under dir_fd without following symlinks.

    Returns (data, had_error). See _read_regular_bytes_counted for the details.
    """
    data, had_error, _, _ = _read_regular_bytes_counted(dir_fd, name)
    return data, had_error


def _open_dir_nofollow(dir_fd: int, name: str) -> int | None:
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        return os.open(name, flags, dir_fd=dir_fd)
    except OSError:
        return None


DURATION_BOUNDS = (30, 60, 120, 300, 600, 1200, 1800, 3600, 7200, 14400, 28800, 86400)
ROUND_BOUNDS = (0, 1, 2, 3, 5, 10)
PIPELINE_FIELDS = ("repo", "runner", "model", "outcome")
FIX_ROUNDS_PER_PR_FIELDS = ("repo", "runner", "model")


def _records(raw: bytes):
    for line in raw.splitlines():
        if line.strip():
            try:
                row = json.loads(line.decode("utf-8"))
            except (ValueError, RecursionError):
                row = None
            yield row if isinstance(row, dict) else None


def _field(row: dict, key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"invalid {key}")
    value.encode("utf-8")
    return value


def _elapsed(start: float | None, end: float | None) -> float | None:
    if start is not None and end is not None and end >= start:
        return end - start
    return None


def _executor_elapsed(row: dict, fallback: float | None) -> float | None:
    wall = row.get("wall_seconds")
    if type(wall) in (int, float):
        try:
            if math.isfinite(wall) and wall >= 0:
                return float(wall)
        except OverflowError:
            pass
    return fallback


def _push_outcomes(raw: bytes) -> dict[tuple[str, str, str], str]:
    finished = {}
    outcomes = {}
    for line in raw.decode("utf-8", errors="replace").splitlines():
        parts = line.split(maxsplit=3)
        if len(parts) != 4:
            continue
        timestamp, job, round_name, event = parts
        key = (job, round_name)
        if event.startswith("end rc="):
            finished[key] = timestamp
        elif event.startswith("start runner="):
            finished.pop(key, None)
        elif key in finished:
            if event.startswith("pushed commits="):
                outcome = "pushed"
            elif event == "no-commit":
                outcome = "no_commit"
            elif event.startswith("FAIL push rc="):
                outcome = "failed"
            else:
                continue
            outcomes[(*key, finished.pop(key))] = outcome
    return outcomes


def _labels(fields: tuple[str, ...], values: tuple[str, ...]) -> str:
    return ",".join(f'{key}="{_escape_label(value)}"' for key, value in zip(fields, values))


class _Histogram:
    def __init__(self, bounds: tuple[int, ...]):
        self.bounds = bounds
        self.buckets: defaultdict[tuple[str, ...], Counter[int]] = defaultdict(Counter)
        self.sums: defaultdict[tuple[str, ...], float] = defaultdict(float)

    def observe(self, key: tuple[str, ...], value: float) -> None:
        self.buckets[key][bisect_left(self.bounds, value)] += 1
        self.sums[key] += value

    def render(self, name: str, fields: tuple[str, ...], description: str):
        # Pruning can lower all components. Text format 0.0.4 exposes the
        # snapshot distribution as separate bucket, sum and count gauges.
        for suffix in ("bucket", "sum", "count"):
            metric = f"{name}_{suffix}"
            yield f"# HELP {metric} {description} ({suffix})."
            yield f"# TYPE {metric} gauge"
            for key, buckets in sorted(self.buckets.items()):
                labels = _labels(fields, key)
                if suffix == "sum":
                    yield f"{metric}{{{labels}}} {_format_number(self.sums[key])}"
                elif suffix == "count":
                    yield f"{metric}{{{labels}}} {sum(buckets.values())}"
                else:
                    count = 0
                    for index, bound in enumerate((*self.bounds, "+Inf")):
                        count += buckets[index]
                        yield f'{metric}{{{labels},le="{bound}"}} {count}'


def _collect_rounds(raw: bytes, events: bytes, histogram: _Histogram,
                    totals: Counter, per_pr: Counter) -> int:
    push = _push_outcomes(events)
    errors = 0
    for row in _records(raw):
        try:
            if row is None:
                raise ValueError("invalid round row")
            repo, runner, model, job, name, finished = (
                _field(row, key)
                for key in ("repo", "runner", "model", "job", "round", "finished_at")
            )
            pr = _field(row, "pr") if row.get("pr") is not None else None
            elapsed = _elapsed(_parse_timestamp(row.get("started_at")), _parse_timestamp(finished))
            if elapsed is None:
                raise ValueError("invalid round duration")
        except ValueError:
            errors += 1
            continue
        outcome = push.get((job, name, finished), "unknown")
        key = tuple(label[:MAX_LABEL_LENGTH] for label in (repo, runner, model, outcome))
        histogram.observe(key, elapsed)
        totals[key] += 1
        if pr is not None:
            per_pr[(repo, pr)] += 1
    return errors


def render(root: Path | str) -> str:
    """Scan day-* batch directories under root and return Prometheus exposition text.

    The scan stops after MAX_ENTRIES directory entries or MAX_TOTAL_BYTES file
    bytes and counts one read error, so that a large jobs root cannot make a
    scrape unbounded.
    """
    outcomes: Counter[tuple[str, str, str, str]] = Counter()
    duration_sum: defaultdict[tuple[str, str], float] = defaultdict(float)
    duration_count: Counter[tuple[str, str]] = Counter()
    executor = _Histogram(DURATION_BOUNDS)
    fix_duration = _Histogram(DURATION_BOUNDS)
    fix_totals: Counter[tuple[str, ...]] = Counter()
    rounds_by_pr: Counter[tuple[str, str]] = Counter()
    observed_prs: dict[tuple[str, str], tuple[float | None, str, str]] = {}
    round_files_ok = True
    running_jobs = 0
    now = time.time()
    last_outcome_ts: float | None = None
    read_errors = 0
    entries_seen = 0
    bytes_read = 0
    scan_capped = False

    try:
        root_fd = os.open(os.fspath(root), os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        read_errors += 1
        root_fd = -1

    if root_fd >= 0:
        try:
            try:
                batch_names = sorted(os.listdir(root_fd))
            except OSError:
                read_errors += 1
                batch_names = []

            for batch_name in batch_names:
                if entries_seen >= MAX_ENTRIES:
                    scan_capped = True
                    break
                entries_seen += 1
                if not batch_name.startswith("day-"):
                    continue
                try:
                    batch_stat = os.lstat(batch_name, dir_fd=root_fd)
                except OSError:
                    read_errors += 1
                    continue
                if stat.S_ISLNK(batch_stat.st_mode):
                    read_errors += 1
                    continue
                if not stat.S_ISDIR(batch_stat.st_mode):
                    continue

                batch_fd = _open_dir_nofollow(root_fd, batch_name)
                if batch_fd is None:
                    read_errors += 1
                    continue
                try:
                    recorded_jobs: set[str] = set()
                    if entries_seen >= MAX_ENTRIES:
                        scan_capped = True
                        break
                    entries_seen += 1
                    if bytes_read >= MAX_TOTAL_BYTES:
                        scan_capped = True
                        break
                    (
                        raw_outcomes,
                        outcome_error,
                        outcome_bytes,
                        outcome_over_budget,
                    ) = _read_regular_bytes_counted(
                        batch_fd,
                        "outcomes.jsonl",
                        budget=MAX_TOTAL_BYTES - bytes_read,
                    )
                    bytes_read += outcome_bytes
                    if outcome_over_budget:
                        scan_capped = True
                        break
                    if bytes_read > MAX_TOTAL_BYTES:
                        scan_capped = True
                        break
                    if outcome_error:
                        read_errors += 1
                    elif raw_outcomes is not None:
                        for record in _records(raw_outcomes):
                            if record is None or not all(
                                isinstance(record.get(field), str)
                                for field in OUTCOME_LABEL_FIELDS
                            ):
                                read_errors += 1
                                continue
                            try:
                                for field in OUTCOME_LABEL_FIELDS:
                                    record[field].encode("utf-8")
                            except UnicodeEncodeError:
                                read_errors += 1
                                continue

                            job_id = record.get("job")
                            if isinstance(job_id, str) and job_id:
                                recorded_jobs.add(job_id)

                            runner = record["runner"][:MAX_LABEL_LENGTH]
                            model = record["model"][:MAX_LABEL_LENGTH]
                            outcome = record["outcome"][:MAX_LABEL_LENGTH]
                            stage = record["stage"][:MAX_LABEL_LENGTH]
                            outcomes[(runner, model, outcome, stage)] += 1

                            started_ts = _parse_timestamp(record.get("started_at"))
                            finished_ts = _parse_timestamp(record.get("finished_at"))
                            if finished_ts is not None:
                                if last_outcome_ts is None or finished_ts > last_outcome_ts:
                                    last_outcome_ts = finished_ts
                            elapsed = _elapsed(started_ts, finished_ts)
                            if elapsed is not None:
                                duration_sum[(runner, model)] += elapsed
                                duration_count[(runner, model)] += 1

                            pr = record.get("pr")
                            legacy = "repo" not in record
                            try:
                                if legacy:
                                    # Preserve old ledger error semantics and
                                    # recover the repository from the PR URL.
                                    repo = "unknown"
                                    if isinstance(pr, str) and pr.startswith("https://github.com/"):
                                        parts = pr.split("/")
                                        if len(parts) == 7 and parts[5] == "pull" and parts[6].isdigit():
                                            repo = "/".join(parts[3:5])
                                    repo.encode("utf-8")
                                else:
                                    repo = _field(record, "repo")
                                if pr is not None:
                                    pr_key = (repo, _field(record, "pr"))
                                    candidate = (started_ts, runner or "unknown", model or "unknown")
                                    prev = observed_prs.get(pr_key)
                                    if prev is None or (
                                        started_ts is not None
                                        and (prev[0] is None or started_ts < prev[0])
                                    ):
                                        observed_prs[pr_key] = candidate
                            except ValueError:
                                read_errors += 1
                                continue
                            duration = _executor_elapsed(record, elapsed)
                            if duration is not None:
                                executor.observe((repo[:MAX_LABEL_LENGTH], runner, model, outcome), duration)
                            elif not legacy:
                                read_errors += 1

                    try:
                        entries = sorted(os.listdir(batch_fd))
                    except OSError:
                        read_errors += 1
                        entries = []

                    round_sources: dict[str, bytes] = {}
                    for entry_name in entries:
                        if entry_name == "outcomes.jsonl":
                            continue
                        if entries_seen >= MAX_ENTRIES:
                            scan_capped = True
                            break
                        entries_seen += 1
                        if entry_name in ("rounds.jsonl", "events.log"):
                            raw, error, size, over_budget = _read_regular_bytes_counted(
                                batch_fd, entry_name, budget=MAX_TOTAL_BYTES - bytes_read
                            )
                            bytes_read += size
                            if over_budget or bytes_read > MAX_TOTAL_BYTES:
                                scan_capped = True
                                break
                            if error:
                                read_errors += 1
                                if entry_name == "rounds.jsonl":
                                    round_files_ok = False
                            if raw is not None:
                                round_sources[entry_name] = raw
                            continue
                        try:
                            entry_stat = os.lstat(entry_name, dir_fd=batch_fd)
                        except OSError:
                            read_errors += 1
                            continue
                        if stat.S_ISLNK(entry_stat.st_mode):
                            read_errors += 1
                            continue
                        if not stat.S_ISDIR(entry_stat.st_mode):
                            continue
                        if entry_name in recorded_jobs:
                            continue

                        job_fd = _open_dir_nofollow(batch_fd, entry_name)
                        if job_fd is None:
                            read_errors += 1
                            continue
                        try:
                            if bytes_read >= MAX_TOTAL_BYTES:
                                scan_capped = True
                                break
                            (
                                raw_status,
                                status_error,
                                status_bytes,
                                status_over_budget,
                            ) = _read_regular_bytes_counted(
                                job_fd,
                                "status",
                                budget=MAX_TOTAL_BYTES - bytes_read,
                            )
                            bytes_read += status_bytes
                            if status_over_budget:
                                scan_capped = True
                                break
                            if bytes_read > MAX_TOTAL_BYTES:
                                scan_capped = True
                                break
                            if status_error:
                                read_errors += 1
                                continue
                            if raw_status is None:
                                continue
                            try:
                                status_text = raw_status.decode("utf-8")
                            except UnicodeDecodeError:
                                read_errors += 1
                                continue
                            status_lines = [
                                line for line in status_text.splitlines() if line.strip()
                            ]
                            last_state = _last_state_line(status_lines)
                            if last_state is not None and not _is_terminal_status(last_state):
                                try:
                                    status_stat = os.lstat("status", dir_fd=job_fd)
                                except OSError:
                                    read_errors += 1
                                    continue
                                if not stat.S_ISREG(status_stat.st_mode):
                                    read_errors += 1
                                    continue
                                if now - status_stat.st_mtime <= MAX_RUNNING_AGE_SECONDS:
                                    running_jobs += 1
                        finally:
                            os.close(job_fd)
                    if "rounds.jsonl" in round_sources:
                        read_errors += _collect_rounds(
                            round_sources["rounds.jsonl"], round_sources.get("events.log", b""),
                            fix_duration, fix_totals, rounds_by_pr,
                        )
                finally:
                    os.close(batch_fd)
                if scan_capped:
                    break
        finally:
            os.close(root_fd)

    if scan_capped:
        read_errors += 1

    lines = [
        "# HELP kovan_job_outcomes Kovan batch job outcomes recorded in the batch directories now on disk, by runner, model, outcome, and stage.",
        "# TYPE kovan_job_outcomes gauge",
    ]
    for (runner, model, outcome, stage), count in sorted(outcomes.items()):
        labels = (
            f'runner="{_escape_label(runner)}",'
            f'model="{_escape_label(model)}",'
            f'outcome="{_escape_label(outcome)}",'
            f'stage="{_escape_label(stage)}"'
        )
        lines.append(f"kovan_job_outcomes{{{labels}}} {count}")

    lines.extend(
        (
            "# HELP kovan_job_duration_seconds_sum Sum of finished Kovan batch job durations in seconds, from the records now on disk.",
            "# TYPE kovan_job_duration_seconds_sum gauge",
        )
    )
    for runner, model in sorted(duration_count):
        labels = f'runner="{_escape_label(runner)}",model="{_escape_label(model)}"'
        lines.append(
            f"kovan_job_duration_seconds_sum{{{labels}}} {_format_number(duration_sum[(runner, model)])}"
        )

    lines.extend(
        (
            "# HELP kovan_job_duration_seconds_count Number of finished Kovan batch jobs with a valid duration, from the records now on disk.",
            "# TYPE kovan_job_duration_seconds_count gauge",
        )
    )
    for runner, model in sorted(duration_count):
        labels = f'runner="{_escape_label(runner)}",model="{_escape_label(model)}"'
        lines.append(
            f"kovan_job_duration_seconds_count{{{labels}}} {duration_count[(runner, model)]}"
        )

    lines.extend(
        (
            "# HELP kovan_jobs_running Kovan batch jobs currently running.",
            "# TYPE kovan_jobs_running gauge",
            f"kovan_jobs_running {running_jobs}",
        )
    )

    if last_outcome_ts is not None:
        lines.extend(
            (
                "# HELP kovan_last_outcome_timestamp_seconds Unix timestamp of the newest finished Kovan job outcome.",
                "# TYPE kovan_last_outcome_timestamp_seconds gauge",
                f"kovan_last_outcome_timestamp_seconds {_format_number(last_outcome_ts)}",
            )
        )

    lines.extend(
        (
            "# HELP kovan_metrics_read_errors Number of unreadable files or invalid lines met during this render.",
            "# TYPE kovan_metrics_read_errors gauge",
            f"kovan_metrics_read_errors {read_errors}",
        )
    )
    rounds_per_pr = _Histogram(ROUND_BOUNDS)
    if round_files_ok and not scan_capped:
        for (repo, pr), (_, runner, model) in observed_prs.items():
            rounds_per_pr.observe(
                (repo[:MAX_LABEL_LENGTH], runner, model),
                rounds_by_pr[(repo, pr)],
            )
    lines.extend(executor.render(
        "kovan_pipeline_executor_duration_seconds", PIPELINE_FIELDS,
        "Kovan executor durations in seconds from retained batch records",
    ))
    lines.extend(fix_duration.render(
        "kovan_pipeline_fix_round_duration_seconds", PIPELINE_FIELDS,
        "Kovan fix-round durations in seconds from retained batch records",
    ))
    lines.extend(rounds_per_pr.render(
        "kovan_pipeline_fix_rounds_per_pr", FIX_ROUNDS_PER_PR_FIELDS,
        "Kovan fix rounds per distinct pull request in retained batch records",
    ))
    lines.extend((
        "# HELP kovan_pipeline_fix_rounds_total Number of Kovan fix rounds in retained batch records.",
        "# TYPE kovan_pipeline_fix_rounds_total gauge",
    ))
    for key, count in sorted(fix_totals.items()):
        lines.append(f"kovan_pipeline_fix_rounds_total{{{_labels(PIPELINE_FIELDS, key)}}} {count}")
    return "\n".join(lines) + "\n"


# One scrape at a time: a scan walks the whole jobs root, so parallel scrapes
# would multiply the work instead of reusing it. render() itself stays lock-free.
_RENDER_LOCK = threading.Lock()


class _MetricsServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], jobs_root: Path | str) -> None:
        self.jobs_root = Path(jobs_root)
        super().__init__(server_address, _MetricsHandler)


class _MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if urlsplit(self.path).path != "/metrics":
            body = b"Not Found\n"
            self.send_response(HTTPStatus.NOT_FOUND)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        with _RENDER_LOCK:
            body = render(self.server.jobs_root).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", PROMETHEUS_CONTENT_TYPE)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def make_server(
    jobs_root: Path | str = DEFAULT_JOBS_ROOT,
    addr: str = DEFAULT_ADDR,
    port: int = DEFAULT_PORT,
) -> ThreadingHTTPServer:
    """Create the HTTP metrics server without starting its loop."""
    return _MetricsServer((addr, port), jobs_root)


def main() -> int:
    jobs_root = os.environ.get("KOVAN_JOBS_ROOT", DEFAULT_JOBS_ROOT)
    addr = os.environ.get("KOVAN_METRICS_ADDR", DEFAULT_ADDR)
    port_raw = os.environ.get("KOVAN_METRICS_PORT", str(DEFAULT_PORT))
    try:
        port = int(port_raw)
        if not (0 <= port <= 65535):
            raise ValueError("port out of range")
    except ValueError as exc:
        print(f"Invalid KOVAN_METRICS_PORT {port_raw!r}: {exc}", file=sys.stderr)
        return 2

    server = make_server(jobs_root=jobs_root, addr=addr, port=port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
