"""Collect token counts and bracket a runner interval with existing onWatch samples."""

from collections import Counter
import math
import os
from pathlib import Path
import re
import time

from routing import RUNNERS, prometheus_query
from stats import event_rows, timestamp

MAX_SAMPLE_GAP = 120
POLL_INTERVAL = 30
DEFAULT_RUN_SECONDS = 105 * 60  # Author timeout plus margin, also used for older events.
TIMEOUT_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def run_seconds(durations):
    if durations:
        parts = [re.fullmatch(r"([0-9]+)([smhd]?)", value) for value in durations]
        if all(parts):
            return sum(float(part[1]) * TIMEOUT_UNITS[part[2]] for part in parts)
    return DEFAULT_RUN_SECONDS


def quota_deltas(series, start, end):
    """Use one unambiguous series per window and reject gaps and observed resets."""
    windows = {}
    for row in series:
        window = row["metric"]["quota_type"]
        if window in windows:
            windows[window] = None
            continue
        samples = sorted((float(stamp), float(value)) for stamp, value in row["values"])
        before = [sample for sample in samples if sample[0] <= start]
        # Allow one provider poll after worker exit before taking the end sample.
        after = [sample for sample in samples if sample[0] >= end + POLL_INTERVAL]
        windows[window] = None
        if not before or not after:
            continue
        left, right = before[-1][0], after[0][0]
        if start - left > MAX_SAMPLE_GAP or right - end > MAX_SAMPLE_GAP:
            continue
        bracket = [(stamp, value) for stamp, value in samples if left <= stamp <= right]
        if any(not math.isfinite(value) or value < 0 for _, value in bracket):
            continue
        if any(b - a > MAX_SAMPLE_GAP or y < x
               for (a, x), (b, y) in zip(bracket, bracket[1:])):
            continue
        windows[window] = (round(bracket[-1][1] - bracket[0][1], 6), left, right)
    return {key: value for key, value in windows.items() if value is not None}


def overlapping_runs(batch, job, round_name, provider, left, right, started_at):
    batches = {batch, *batch.parent.glob("day-*")}
    for directory in batches:
        active = {}
        events = event_rows(directory / "events.log", Counter(), worker_intervals=True)
        for stamp, key, event, labels in sorted(events, key=lambda row: row[0]):
            at = stamp.timestamp()
            if event == "start" and at <= right:
                if directory == batch and key == (job, round_name) and at == started_at:
                    continue
                if RUNNERS.get(labels[0], {}).get("provider") == provider:
                    active[key] = at + run_seconds(labels[2:])
            elif event == "end" and key in active:
                if at >= left:
                    return True
                del active[key]
        if any(expires >= left for expires in active.values()):
            return True
    return False


def quota_fields(batch, job, round_name, runner, started_at, finished_at):
    result = {"quota_delta": {}, "estimated": False, "quota_reason": "quota_unavailable"}
    source = os.environ.get("KOVAN_PROMETHEUS_URL")
    provider = RUNNERS.get(runner, {}).get("provider")
    if not (provider and started_at and finished_at):
        return result
    try:
        start, end = map(lambda value: timestamp(value).timestamp(), (started_at, finished_at))
        batch = Path(batch)
        result["estimated"] = overlapping_runs(batch, job, round_name, provider, start, end, start)
        if not source:
            return result
        deadline = end + MAX_SAMPLE_GAP
        # The existing scraper and provider poll run independently. Query raw
        # samples so Prometheus cannot substitute a stale value at a boundary.
        expression = f'onwatch_quota_utilization_percent{{provider="{provider}"}}'
        windows = set(RUNNERS[runner].get("windows", ()))
        while True:
            now = min(time.time(), deadline)
            seconds = math.ceil(now - start + MAX_SAMPLE_GAP + 1)
            series = prometheus_query(source, f"{expression}[{seconds}s]", "matrix", time=now)
            deltas = quota_deltas(series, start, end)
            if (deltas and windows <= deltas.keys()) or now >= deadline:
                break
            time.sleep(min(10, deadline - now))
        if deltas:
            estimated = overlapping_runs(
                batch, job, round_name, provider,
                min(delta[1] for delta in deltas.values()), max(delta[2] for delta in deltas.values()), start,
            )
            result.update(quota_delta={key: value[0] for key, value in deltas.items()},
                          estimated=result["estimated"] or estimated, quota_reason=None)
        elif now >= deadline:
            result["quota_reason"] = "quota_timeout"
    except (ValueError, KeyError, TypeError, IndexError, OSError, OverflowError):
        pass
    return result
