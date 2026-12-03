"""Batch-local admission limits for jobs and fix rounds."""

import errno
import fcntl
import os
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from . import jobs
from .routing import Refused


def limit(name, default, minimum=1, maximum=None):
    requirement = (f"an integer from {minimum} to {maximum}" if maximum is not None
                   else f"an integer at least {minimum}")
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        raise Refused(f"{name} must be {requirement}") from None
    if value < minimum or (maximum is not None and value > maximum):
        raise Refused(f"{name} must be {requirement}")
    return value


@contextmanager
def lock(batch):
    # Lock the batch directory itself so admission needs no new writable file.
    fd = os.open(batch.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def fix_lock_held(path):
    """Probe the existing job lock without creating or waiting on it."""
    lock_path = path / ".fix.lock"
    # A symlink or a FIFO here must not make the probe raise or block; only a
    # regular file can hold the lock this probe looks for.
    if lock_path.is_symlink() or (lock_path.exists() and not lock_path.is_file()):
        return False
    try:
        with jobs.open_regular(lock_path, os.O_RDONLY, "r") as lock_file:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(lock_file, fcntl.LOCK_UN)
    except FileNotFoundError:
        pass
    except Refused:
        # The file became non-regular between the check above and the open.
        return False
    except OSError as exc:
        # Only the check-to-open swap races mean "unheld": a symlink swapped
        # in gives ELOOP under O_NOFOLLOW and a FIFO opened non-blocking can
        # give ENXIO. Another error, such as EMFILE or EACCES, says nothing
        # about the lock, so it must surface instead of releasing the slot.
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            return False
        raise
    return False


def run_holds_slot(lines, fix, attempt, cutoff, now, *, path):
    """Return whether a run is started, reserved, or waiting on its job lock."""
    started = routed = queued = False
    for line in lines:
        event = jobs.parse_event(0, line)
        stamp = jobs.parse_time(event["time"])
        if stamp is None:
            continue
        subject, _, message = event["text"].partition(" ")
        if fix is None:
            is_start = event["kind"] == "start"
            is_routing = message.startswith('{"action": "dispatch",')
        else:
            is_start = event["kind"] == "fix_start" and subject == fix
            is_routing = subject == fix and message.startswith('{"action": "fix",')
        if is_start and (attempt is None or stamp >= attempt):
            started = True
        elif is_routing and cutoff < stamp <= now:
            routed = True
        elif (fix is not None and subject == fix and event["kind"] == "queued"
              and (attempt is None or stamp >= attempt)):
            queued = True
    return started or routed or (queued and fix_lock_held(path))


def running_count(batch, paths, events, outcomes, now, window_seconds):
    cutoff = now - timedelta(seconds=window_seconds)
    running = 0
    for path in paths:
        job_events = events.get(path.name, [])
        status = jobs.read_lines(path / "status")
        attempt = jobs.parse_time(status[0].split(maxsplit=1)[0]) if status else None
        fixes = [spec.stem for spec in path.glob("*.md")
                 if spec.stem not in jobs.JOB_OWNED_MD and jobs.IDENTIFIER.fullmatch(spec.stem)
                 and not spec.is_symlink() and spec.is_file()]
        for fix in (None, *fixes):
            state = batch.run_state(path, fix, job_events, outcomes)
            if state["outcome"] != "running" and not state["pending"]:
                continue
            # A job whose helper wrote a status line has begun. A directory
            # created before the helper ran has no such record, so it needs a
            # start event or a record still inside the window.
            if fix is None and attempt is not None and cutoff < attempt <= now:
                running += 1
            elif run_holds_slot(job_events, fix, attempt, cutoff, now, path=path):
                running += 1
    return running


def start_counts(events, now, window_seconds):
    cutoff = now - timedelta(seconds=window_seconds)
    started = 0
    reserved = set()
    for lines in events.values():
        for line in lines:
            event = jobs.parse_event(0, line)
            stamp = jobs.parse_time(event["time"])
            if stamp is None:
                continue
            subject, _, message = event["text"].partition(" ")
            key = event["job"], subject
            kind = event["kind"]
            if kind in {"start", "fix_start"}:
                started += cutoff < stamp <= now
                reserved.discard(key)
            elif kind in {"fail", "skip", "done", "pushed", "no_commit"}:
                reserved.discard(key)
            elif message.startswith(('{"action": "dispatch",', '{"action": "fix",')):
                # The routing decision is logged before the child starts. An orphaned
                # reservation from a helper that died before its first event expires
                # with the rolling window.
                if cutoff < stamp <= now:
                    reserved.add(key)
    return started, len(reserved)


def snapshot(batch, paths, events, outcomes):
    max_running = limit("KOVAN_MAX_RUNNING", 8)
    max_new = limit("KOVAN_MAX_NEW_PER_WAKE", 10)
    seconds = limit("KOVAN_WAKE_SECONDS", 900, 60, 86400)
    now = datetime.now(UTC)
    running = running_count(batch, paths, events, outcomes, now, seconds)
    started, reserved = start_counts(events, now, seconds)
    return {
        "running": running,
        "free": max(0, max_running - running),
        "max_running": max_running,
        "started_in_window": started,
        "max_new_per_wake": max_new,
        "window_seconds": seconds,
    }, reserved


def check(batch):
    """Check admission while the caller holds the batch lock."""
    state, reserved = snapshot(batch, batch.job_paths(), *batch.records())
    if state["free"] == 0:
        raise Refused(f"KOVAN_MAX_RUNNING={state['max_running']} reached ({state['running']} running)")
    started = state["started_in_window"]
    if started + reserved >= state["max_new_per_wake"]:
        raise Refused(f"KOVAN_MAX_NEW_PER_WAKE={state['max_new_per_wake']} reached "
                      f"({started} starts in window, {reserved} awaiting start)")


def list_batch(batch):
    with lock(batch):
        events, outcomes = batch.records()
        paths = batch.job_paths()
        state, reserved = snapshot(batch, paths, events, outcomes)
        state["awaiting_start"] = reserved
        return {"jobs": [batch.job_state(path, events, outcomes) for path in paths],
                "capacity": state}
