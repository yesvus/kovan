"""Batch-local dispatch and job state."""

import fcntl
import json
import os
import re
import stat
import subprocess
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from threading import Thread
from time import monotonic, sleep, time_ns
from zoneinfo import ZoneInfo

from . import capacity
from .routing import Refused, override, quota, route, task_for
from .stalls import NANOSECONDS, STALL_EVENT, activity_mtime, spec_mtime, stall_threshold

ISTANBUL = ZoneInfo("Europe/Istanbul")
IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")
MAX_WAIT_SECONDS = 30
EVENT_POLL_INTERVAL = 0.05
# Markdown files run-job.sh and dispatch-job.sh write into a job directory.
JOB_OWNED_MD = frozenset({"scope", "issue", "author", "review", "pr-body", "summary"})
WAIT_RUNS_MAX_SECONDS = 1800
WAIT_RUNS_MAX_RUNS = 50
WAIT_RUNS_POLL_INTERVAL = 5
ISSUE_SUBJECT = r"#[0-9]+"
ANY_SUBJECT = rf"(?:{ISSUE_SUBJECT}|{IDENTIFIER.pattern})"
EVENT_KINDS = (
    ("start", re.compile(rf"^{ISSUE_SUBJECT} start(?:\s|$)")),
    ("author_exit", re.compile(rf"^{ISSUE_SUBJECT} author rc=[0-9]+$")),
    ("done", re.compile(rf"^{ISSUE_SUBJECT} DONE(?:\s|$)")),
    ("skip", re.compile(rf"^{ISSUE_SUBJECT} SKIP(?:\s|$)")),
    ("fail", re.compile(rf"^{ANY_SUBJECT} FAIL(?:\s|$)")),
    ("warn", re.compile(rf"^{ANY_SUBJECT} WARN(?:\s|$)")),
    ("queued", re.compile(rf"^{IDENTIFIER.pattern} queued$")),
    ("fix_start", re.compile(rf"^{IDENTIFIER.pattern} start(?:\s|$)")),
    ("fix_end", re.compile(rf"^{IDENTIFIER.pattern} end rc=[0-9]+$")),
    ("pushed", re.compile(rf"^{IDENTIFIER.pattern} pushed(?:\s|$)")),
    ("no_commit", re.compile(rf"^{IDENTIFIER.pattern} no-commit$")),
)
JOB_LINE = re.compile(r"\S+ \S+ #([0-9]+) (.*)")
PR_TOKEN = re.compile(r"(?<!\S)pr=(\S+)")
HEAD_TOKEN = re.compile(r"(?<!\S)head=([0-9a-f]{40,64})(?!\S)")
RC_TOKEN = re.compile(r"(?<!\S)rc=(-?[0-9]+)(?!\S)")
# The helpers write "...Z"; append_event writes an ISO offset from UTC.
EVENT_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|\+00:00)"
)


def event_time(token):
    """Return the token when it is a UTC timestamp a batch log can contain."""
    if not EVENT_TIME.fullmatch(token):
        return None
    try:
        parsed = datetime.fromisoformat(token)
    except ValueError:
        return None
    return token if parsed.utcoffset() == timedelta(0) else None


def parse_time(token):
    """Parse a batch log timestamp into an aware datetime, or None."""
    if not isinstance(token, str):
        return None
    try:
        parsed = datetime.fromisoformat(token)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def classify_event(text):
    if STALL_EVENT.fullmatch(text):
        return "stalled"
    for kind, pattern in EVENT_KINDS:
        if pattern.match(text):
            return kind
    return "other"


def parse_event(seq, line):
    parts = line.split(maxsplit=2)
    timestamp = None
    if len(parts) == 3 and IDENTIFIER.fullmatch(parts[1]):
        timestamp = event_time(parts[0])
    if timestamp is None:
        job_id, text = None, line
    else:
        _, job_id, text = parts
    kind = classify_event(text)
    failed = kind == "fail" or any(int(match[1]) != 0 for match in RC_TOKEN.finditer(text))
    return {
        "seq": seq,
        "time": timestamp,
        "job": job_id,
        "text": text,
        "kind": kind,
        "failed": failed,
    }


def plan_valid(now, plan_date):
    """Check the window using the recorded time of the check-in direction."""
    if now.utcoffset() is None or plan_date is None or plan_date.utcoffset() is None:
        return False
    next_day = plan_date.astimezone(ISTANBUL).date() + timedelta(days=1)
    closes = datetime.combine(next_day, time(8), ISTANBUL)
    return plan_date <= now < closes


def attempt_time(lines):
    return parse_time(lines[0].split(maxsplit=1)[0]) if lines and lines[0].split() else None


def validate_id(value):
    if not IDENTIFIER.fullmatch(value):
        raise Refused("invalid job id or fix name")
    return value


def open_regular(path, flags, mode):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Refused("batch files must be regular files")
    return os.fdopen(fd, mode, encoding="utf-8")


def read_lines(path, *, keep_partial=False):
    try:
        with open_regular(path, os.O_RDONLY, "r") as file:
            # Concurrent appenders may be in the middle of the last record.
            if keep_partial:
                return file.readlines()
            return [line.rstrip("\n") for line in file if line.endswith("\n")]
    except FileNotFoundError:
        return []


def launch(args, *, cwd, env):
    process = subprocess.Popen(
        args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )
    Thread(target=process.wait, daemon=True).start()
    return process.pid


class Batch:
    def __init__(self, directory, prometheus_url, fix_helper, plan_date):
        self.directory = Path(directory).resolve(strict=True)
        if not self.directory.is_dir():
            raise Refused("batch directory must exist")
        self.prometheus_url = prometheus_url
        self.fix_helper = Path(fix_helper)
        if not self.fix_helper.is_absolute():
            raise Refused("fix helper must be an absolute configured path")
        self.plan_date = plan_date

    def check_window(self):
        if not plan_valid(datetime.now(UTC), self.plan_date):
            raise Refused("no active check-in plan")

    def job_path(self, job_id):
        validate_id(job_id)
        if job_id == "nogh":
            raise Refused("reserved job id")
        return self.directory / job_id

    def existing_job(self, job_id):
        path = self.job_path(job_id)
        if path.is_symlink() or not path.is_dir():
            raise Refused("job directory does not exist")
        return path

    def quota(self):
        return quota(self.prometheus_url)

    def route(self, task_class):
        task_for(task_class)
        return route(task_class, self.quota())

    def select_executor(self, task_class, model, reason):
        task_for(task_class)
        usage = self.quota()
        if model is None:
            return route(task_class, usage)
        return override(task_class, model, reason, usage)

    def append_event(self, subject, message, *, status=None):
        line = f"{datetime.now(UTC).isoformat()} {subject} {message}\n"
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
        try:
            if status is not None:
                with open_regular(status, flags, "a") as log:
                    log.write(line)
        finally:
            with open_regular(self.directory / "events.log", flags, "a") as log:
                log.write(line)

    def launch_failure(self, subject, message, error, *, status=None):
        try:
            self.append_event(subject, "FAIL launch rc=1", status=status)
        except (OSError, Refused):
            raise Refused(f"{message} ({type(error).__name__}); could not fully record failure") from error
        raise Refused(f"{message} ({type(error).__name__})") from error

    def dispatch(self, issue, task_class, scope, job_id, model=None, reason=None):
        self.check_window()
        task_for(task_class)
        if type(issue) is not int or issue < 1:
            raise Refused("issue must be a positive integer")
        if not scope.strip():
            raise Refused("dispatch scope is required")
        path = self.job_path(job_id)
        if path.exists() or path.is_symlink():
            raise Refused("job directory already exists")
        decision = self.select_executor(task_class, model, reason)
        with capacity.lock(self):
            self.check_window()
            capacity.check(self)
            return self._start_job(issue, scope, path, model, decision)

    def _start_job(self, issue, scope, path, model, decision):
        job_id = path.name
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            raise Refused("job directory already exists") from None
        subject = f"{job_id} #{issue}"
        try:
            (path / "scope.md").write_text(scope, encoding="utf-8")
            event = {"action": "dispatch", "issue": issue, "override": model is not None, **decision}
            self.append_event(subject, json.dumps(event))
            runner = Path(__file__).with_name("run-job.sh").resolve()
            env = {**os.environ, "KOVAN_BATCH_DIR": str(self.directory),
                   "KOVAN_BATCH_DATE": self.plan_date.astimezone(ISTANBUL).strftime("%Y%m%d")}
            self.check_window()
            pid = launch(
                [str(runner), job_id, str(issue), decision["runner"], decision["model"], "none", "none"],
                cwd=self.directory, env=env,
            )
        except Exception as error:
            self.launch_failure(subject, f"failed to launch job {job_id}", error, status=path / "status")
        return {"job": job_id, "pid": pid, **decision}

    def fix(self, job_id, name, spec, model=None, reason=None):
        self.check_window()
        validate_id(name)
        if name in JOB_OWNED_MD:
            raise Refused("fix name is a job-owned file")
        if not spec.strip():
            raise Refused("fix spec is required")
        path = self.existing_job(job_id)
        worktree = path / "wt"
        gitfile = worktree / ".git"
        if worktree.is_symlink() or not worktree.is_dir() or gitfile.is_symlink() or not gitfile.is_file():
            raise Refused("job has no existing worktree")
        state = self.job_state(path, *self.records())
        if state["exit_code"] is None and not state["outcomes"]:
            raise Refused("job is still running")
        spec_path = path / f"{name}.md"
        if spec_path.exists() or spec_path.is_symlink():
            raise Refused("fix spec already exists")
        # The helper writes <name>.out, <name>.log and similar files next to
        # the dispatch's own diagnostics, so the name may not match any entry.
        if any(entry == name or entry.startswith(f"{name}.") for entry in os.listdir(path)):
            raise Refused("fix name collides with an existing job file")
        decision = self.select_executor("small-review-fix", model, reason)
        with capacity.lock(self):
            capacity.check(self)
            return self._start_fix(path, name, spec, model, decision)

    def _start_fix(self, path, name, spec, model, decision):
        job_id = path.name
        spec_path = path / f"{name}.md"
        with open_regular(path / ".fix.lock", os.O_RDWR | os.O_CREAT, "r+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused("a fix is already running for this job") from None
        # Best-effort refusal only: the lock is released here. The helper takes
        # it itself and queues behind a fix that is already running.
        self.check_window()
        try:
            spec_file = open_regular(spec_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, "w")
        except FileExistsError:
            raise Refused("fix spec already exists") from None
        subject = f"{job_id} {name}"
        try:
            with spec_file:
                spec_file.write(spec)
            event = {"action": "fix", "override": model is not None, **decision}
            self.append_event(subject, json.dumps(event))
            self.check_window()
            pid = launch(
                [str(self.fix_helper), job_id, name, decision["runner"], decision["model"]],
                cwd=self.directory, env={**os.environ, "KOVAN_BATCH_DIR": str(self.directory)},
            )
        except Exception as error:
            self.launch_failure(subject, f"failed to launch fix {job_id}/{name}", error)
        return {"job": job_id, "fix": name, "pid": pid, **decision}

    def records(self, lines=None):
        if lines is None:
            lines = read_lines(self.directory / "events.log")
        return self.event_records(lines), self.outcome_records()

    def event_records(self, lines):
        events = {}
        for line in lines:
            parts = line.split(maxsplit=2)
            if len(parts) == 3 and IDENTIFIER.fullmatch(parts[1]):
                events.setdefault(parts[1], []).append(line)
        return events

    def outcome_records(self, *, strict=True):
        outcomes = {}
        for line in read_lines(self.directory / "outcomes.jsonl"):
            try:
                row = json.loads(line)
                job_id = validate_id(row["job"])
            except Refused:
                if strict:
                    raise
                # Stall detection reads the same log but must not refuse the
                # event stream over one bad row. Drop it and let the status and
                # event records decide the run state; a `DONE pr=` status line
                # stays pending, so no stall is written for it. Rows whose job
                # id fails validate_id are dropped the same way.
                continue
            except (ValueError, TypeError, KeyError):
                if strict:
                    raise Refused("invalid batch outcome record") from None
                continue
            outcomes.setdefault(job_id, []).append(row)
        return outcomes

    def job_state(self, path, events, outcomes):
        job_id = path.name
        lines = read_lines(path / "status")
        # The helper also writes status lines, with a fix name in place of
        # #issue. They are reported as status but never set the job exit code.
        latest = next((line for line in reversed(lines)
                       if re.match(r"\S+ \S+ #[0-9]+ ", line)), "")
        outcome = outcomes.get(job_id, [])
        failure = re.search(r" FAIL \S+ rc=(\d+)$", latest)
        exit_code = int(failure[1]) if failure else None
        if re.search(r" (?:DONE|SKIP) ", latest) or (
            outcome and outcome[-1].get("outcome") in {"pr", "no_change"}
        ):
            exit_code = 0
        return {"job": job_id, "status": lines[-1] if lines else None, "exit_code": exit_code,
                "events": events.get(job_id, []), "outcomes": outcome}

    def status(self, job_id):
        return self.job_state(self.existing_job(job_id), *self.records())

    def job_paths(self):
        return [path for path in sorted(self.directory.iterdir())
                if path.name != "nogh" and IDENTIFIER.fullmatch(path.name)
                and not path.is_symlink() and path.is_dir()]

    def list(self):
        records = self.records()
        return [self.job_state(path, *records) for path in self.job_paths()]

    def stall_targets(self, events):
        for path in sorted(self.directory.iterdir()):
            if (path.name == "nogh" or not IDENTIFIER.fullmatch(path.name)
                    or path.is_symlink() or not path.is_dir()):
                continue
            yield path, None
            try:
                status_lines = read_lines(path / "status")
            except (OSError, Refused):
                # An unreadable status is reported by the target scan; without
                # an attempt boundary the specs stay candidates as before.
                status_lines = []
            try:
                specs = sorted(path.glob("*.md"))
            except OSError:
                specs = []
            for spec in specs:
                name = spec.stem
                if (name not in JOB_OWNED_MD and IDENTIFIER.fullmatch(name)
                        and not spec.is_symlink() and spec.is_file()
                        and self.fix_current(name, events.get(path.name, []), status_lines)):
                    yield path, name

    def fix_current(self, fix_name, events, status_lines):
        """Return True when the current attempt records this fix starting."""
        attempt = attempt_time(status_lines)
        if attempt is None:
            # Without a status line there is no attempt boundary, so an old
            # spec cannot be told apart from one whose run has no activity yet.
            return True
        for line in events:
            parts = line.split(maxsplit=3)
            if len(parts) < 3 or parts[2] != fix_name:
                continue
            stamp = parse_time(parts[0])
            if stamp is None or stamp < attempt:
                continue
            text = parts[3] if len(parts) == 4 else ""
            if text == "queued" or re.match(r"start(?:\s|$)", text):
                return True
            try:
                routed = json.loads(text)
            except (ValueError, AttributeError, TypeError):
                routed = None
            if isinstance(routed, dict) and routed.get("action") == "fix":
                return True
        # A reused job id can leave earlier attempts' fix specs behind. Only a
        # spec the current attempt queued, started or routed is a stall target.
        return False

    def fix_queued(self, fix_name, events, status_lines):
        """Return True while a fix waits on the job lock instead of working."""
        attempt = attempt_time(status_lines)
        queued = False
        for line in events:
            parts = line.split(maxsplit=3)
            if len(parts) < 3 or parts[2] != fix_name:
                continue
            stamp = parse_time(parts[0])
            if attempt is None or stamp is None or stamp < attempt:
                continue
            text = parts[3] if len(parts) == 4 else ""
            if text == "queued":
                queued = True
            elif re.match(r"start(?:\s|$)", text):
                return False
        return queued

    def observe_runs(self, threshold, targets=None, *, since=None):
        # Lock the directory inode so independent servers serialize detection
        # without creating a lock file or taking the runner's fix lock.
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            raw = read_lines(self.directory / "events.log", keep_partial=True)
            partial = bool(raw and not raw[-1].endswith("\n"))
            lines = [line.rstrip("\n") for line in (raw[:-1] if partial else raw)]
            if since is not None and since > len(lines):
                raise Refused("since is beyond the end of events.log")
            events, outcomes = self.event_records(lines), self.outcome_records(strict=False)
            reported = {}
            for name, job_events in events.items():
                for line in job_events:
                    if match := STALL_EVENT.fullmatch(line.split(maxsplit=2)[2]):
                        key = (name, match[1])
                        reported[key] = max(reported.get(key, -1), int(match[3]))
            states = []
            failure = None
            now = time_ns()
            for path, fix_name in self.stall_targets(events) if targets is None else targets:
                job_events = events.get(path.name, [])
                state = None
                try:
                    status_lines = read_lines(path / "status")
                    state = self.run_state(
                        path, fix_name, job_events, outcomes, status_lines=status_lines,
                    )
                    if state["outcome"] == "running" and not (
                            fix_name is not None
                            and self.fix_queued(fix_name, job_events, status_lines)):
                        newest = activity_mtime(
                            path, fix_name, job_events, attempt_time(status_lines),
                            open_regular, parse_time,
                        )
                        if newest is None:
                            # The spec is only the baseline for a run that has
                            # not written any activity yet, not activity itself.
                            newest = spec_mtime(path, fix_name, open_regular)
                        if newest is not None and now - newest >= threshold * NANOSECONDS:
                            idle = (now - newest) // NANOSECONDS
                            subject = "job" if fix_name is None else f"fix={fix_name}"
                            key = (path.name, subject)
                            # Record the stall before appending, so a failing
                            # log write cannot leave the run looking active.
                            state.update(outcome="stalled", idle_seconds=idle)
                            if reported.get(key, -1) < newest:
                                # An incomplete runner record is left untouched
                                # so a later poll can append the event safely.
                                if not partial:
                                    try:
                                        self.append_event(
                                            path.name,
                                            f"stalled {subject} idle_seconds={idle} activity_ns={newest}",
                                        )
                                    except OSError:
                                        # Keep this scan's stall and leave the key
                                        # unreported, so a later poll retries.
                                        pass
                                    else:
                                        reported[key] = newest
                except (OSError, Refused) as error:
                    if targets is not None:
                        # A requested run still returns the state read so far;
                        # only a failure before run_state is fatal.
                        if state is None:
                            raise
                        states.append(state)
                        continue
                    if failure is None:
                        failure = error
                    continue
                states.append(state)
            if failure is not None and not states:
                # Keep refusing when every scanned target is unreadable.
                raise failure
            return states
        finally:
            os.close(fd)

    def events(self, since=0, wait_seconds=0, limit=200):
        if type(since) is not int or since < 0:
            raise Refused("since must be a non-negative integer")
        if type(wait_seconds) is not int or wait_seconds < 0:
            raise Refused("wait_seconds must be a non-negative integer")
        if type(limit) is not int or limit < 1:
            raise Refused("limit must be a positive integer")
        wait_seconds = min(wait_seconds, MAX_WAIT_SECONDS)
        threshold = stall_threshold()
        log_path = self.directory / "events.log"
        self.observe_runs(threshold, since=since)
        lines = read_lines(log_path)
        if since == len(lines) and wait_seconds > 0:
            deadline = monotonic() + wait_seconds
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                sleep(min(EVENT_POLL_INTERVAL, remaining))
                self.observe_runs(threshold, since=since)
                lines = read_lines(log_path)
                if since > len(lines):
                    raise Refused("since is beyond the end of events.log")
                if len(lines) > since:
                    break
        selected = lines[since : since + limit]
        items = [parse_event(seq, line) for seq, line in enumerate(selected, start=since + 1)]
        return {"events": items, "cursor": since + len(selected)}

    def run_state(self, path, fix_name, events, outcomes, *, status_lines=None):
        """Classify one job or fix round from the files the helpers write.

        The result carries a private "pending" flag while a `DONE pr=` status
        line has no outcome row yet; wait_runs strips it.
        """
        job_id = path.name
        lines = read_lines(path / "status") if status_lines is None else status_lines
        # The first status line marks the current attempt. A reused job id may
        # still have rows and events from an earlier attempt in the batch logs.
        attempt = attempt_time(lines)
        rows = [row for row in outcomes.get(job_id, [])
                if attempt is not None and (done := parse_time(row.get("finished_at"))) is not None
                and done >= attempt]
        row = rows[-1] if rows else {}
        state = {"job": job_id, "fix": fix_name, "issue": row.get("issue"),
                 "pr": row.get("pr"), "head": None, "outcome": "running", "pending": False}
        if state["issue"] is not None:
            try:
                state["issue"] = int(state["issue"])
            except (TypeError, ValueError):
                state["issue"] = None
        for line in lines:
            match = JOB_LINE.fullmatch(line)
            if match and state["issue"] is None:
                state["issue"] = int(match[1])
            if match and state["pr"] is None and (token := PR_TOKEN.search(match[2])):
                state["pr"] = token[1]
        if fix_name is None:
            state["head"] = row.get("head")
            if row:
                if row.get("outcome") == "pr":
                    state["outcome"] = "done"
                elif row.get("outcome") == "no_change" or row.get("stage") == "no_commit":
                    state["outcome"] = "no_commit"
                else:
                    state["outcome"] = "failed"
                return state
            record_failed = False
            for line in reversed(lines):
                match = JOB_LINE.fullmatch(line)
                if not match:
                    continue
                text = match[2]
                if text == "WARN outcome record failed":
                    # run-job.sh writes this when `record` fails, so no row will follow.
                    record_failed = True
                    continue
                if re.match(r"DONE pr=", text):
                    # run-job.sh appends the outcome row, with the head, after this line.
                    state["outcome"], state["pending"] = "done", not record_failed
                elif re.match(r"(?:DONE no-commits|SKIP|FAIL no_commit)(?:\s|$)", text):
                    state["outcome"] = "no_commit"
                elif re.match(r"FAIL\s", text):
                    state["outcome"] = "failed"
                else:
                    continue
                break
            return state
        for line in events:
            parts = line.split(maxsplit=3)
            if len(parts) < 3 or parts[2] != fix_name:
                continue
            stamp = parse_time(parts[0])
            if attempt is None or stamp is None or stamp < attempt:
                continue
            text = parts[3] if len(parts) == 4 else ""
            if re.match(r"pushed(?:\s|$)", text):
                state["outcome"] = "done"
                state["head"] = (head[1] if (head := HEAD_TOKEN.search(text)) else None)
            elif text == "no-commit":
                state["outcome"] = "no_commit"
            elif re.match(r"FAIL(?:\s|$)", text):
                state["outcome"] = "failed"
        return state

    def wait_runs(self, runs, timeout_seconds=600, stall_seconds=None):
        """Block until a listed job or fix round has ended, or the timeout passes."""
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= WAIT_RUNS_MAX_SECONDS:
            raise Refused(f"timeout_seconds must be an integer from 1 to {WAIT_RUNS_MAX_SECONDS}")
        if type(runs) is not type([]) or not 1 <= len(runs) <= WAIT_RUNS_MAX_RUNS:
            raise Refused(f"runs must be a list of 1 to {WAIT_RUNS_MAX_RUNS} entries")
        targets = []
        for run in runs:
            if type(run) is not dict or not {"job_id"} <= run.keys() <= {"job_id", "fix_name"}:
                raise Refused("each run needs job_id and an optional fix_name")
            job_id, fix_name = run["job_id"], run.get("fix_name")
            if type(job_id) is not str or (fix_name is not None and type(fix_name) is not str):
                raise Refused("job_id and fix_name must be strings")
            path = self.existing_job(job_id)
            if fix_name is not None:
                validate_id(fix_name)
                if fix_name in JOB_OWNED_MD:
                    raise Refused("fix name is a job-owned file")
                spec = path / f"{fix_name}.md"
                if spec.is_symlink() or not spec.is_file():
                    raise Refused("fix does not exist")
            targets.append((path, fix_name))
        threshold = stall_threshold(stall_seconds)
        deadline = monotonic() + timeout_seconds
        while True:
            states = self.observe_runs(threshold, targets)
            remaining = deadline - monotonic()
            settled = any(item["outcome"] != "running" and not item["pending"] for item in states)
            if settled or remaining <= 0:
                timed_out = not settled
                for item in states:
                    if item["outcome"] == "stalled":
                        continue
                    if item.pop("pending") and settled:
                        # Its outcome row has not landed; the head is not known yet.
                        item["outcome"] = "running"
                return {"runs": states, "timed_out": timed_out}
            sleep(min(WAIT_RUNS_POLL_INTERVAL, remaining))
