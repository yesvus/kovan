#!/usr/bin/env python3
"""Report Kovan batch activity for one Istanbul operating window."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
from statistics import median
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo


OUTCOMES_FILE = "outcomes.jsonl"
EVENTS_FILE = "events.log"
ROUNDS_FILE = "rounds.jsonl"
UNFINISHED_RUN_CAP = timedelta(hours=1)
DEFAULT_CONCURRENCY_CAP = 8
LEAD_TIME_PHASES = (
    "queue",
    "executor_run",
    "ci_wait",
    "independent_review_wait",
    "orchestrator_review_wait",
    "fix_rounds",
    "owner_wait",
    "total",
)


@dataclass(frozen=True)
class Run:
    start: datetime
    end: datetime | None
    runner: str
    model: str
    outcome: str | None = None


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("expected a timestamp string")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("expected a timestamp with an offset")
    return result.astimezone(timezone.utc)


def lines(path):
    # The writers create these files on first append, so an empty batch may
    # have neither file and a running batch may only have events.
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            yield from stream
    except FileNotFoundError:
        return


def read_outcomes(path, invalid):
    jobs = {}
    for line in lines(path):
        start = None
        try:
            row = json.loads(line)
            start = timestamp(row["started_at"])
            end = timestamp(row["finished_at"])
            job, runner, model, outcome = (
                row[key] for key in ("job", "runner", "model", "outcome")
            )
            if end < start or not all(
                isinstance(value, str) and value for value in (job, runner, model, outcome)
            ):
                raise ValueError("invalid job record")
            jobs[job] = Run(start, end, runner, model, outcome)
        except (ValueError, KeyError, TypeError, OverflowError):
            invalid[start] += 1
    return jobs


JOB_STATUS = {"WARN", "branch", "author"}
FIX_STATUS = {"queued", "WARN", "FAIL", "dirty-worktree", "no-commit", "pushed", "stalled"}
JOB_EVENTS = JOB_STATUS | {"start", "end", "DONE", "SKIP", "FAIL", "stalled"}
FIX_EVENTS = FIX_STATUS | {"start", "end"}


def parse_event(line, *, worker_intervals=False):
    job, event, *details = line.split()
    round_name = None
    if re.fullmatch(r"#[0-9]+", event):
        event, *details = details
    elif event not in JOB_EVENTS or (
        details and (details[0] in FIX_EVENTS or details[0].startswith("{"))
        and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", event)
    ):
        round_name = event
        event, *details = details

    if event.startswith("{"):
        action = json.loads(" ".join((event, *details))).get("action")
        if action == ("fix" if round_name else "dispatch"):
            return (job, round_name), "status", ()
    elif event == "start":
        fields = dict(token.split("=", 1) for token in details if "=" in token)
        if "author" in fields and round_name is None:
            runner, _, model = fields["author"].partition(":")
        else:
            runner, model = fields["runner"], fields["model"]
        if runner and model:
            labels = (runner, model)
            if worker_intervals and round_name:
                labels += (fields.get("timeout", ""), fields.get("kill_after", ""))
            return (job, round_name), "start", labels
    elif worker_intervals and event == "stalled":
        # The monitor writes "stalled job" or "stalled fix=<name>".
        if round_name is None and details and details[0].startswith("fix="):
            round_name = details[0].removeprefix("fix=")
        return (job, round_name), "end", ()
    elif (
        event == "end"
        or (round_name is None and event in {"DONE", "SKIP", "FAIL"})
        or (worker_intervals and event == "FAIL")
        or (worker_intervals and round_name is None and event == "author"
            and len(details) == 1 and re.fullmatch(r"rc=\d+", details[0]))
    ):
        return (job, round_name), "end", ()
    elif event in (FIX_STATUS if round_name else JOB_STATUS | {"stalled"}):
        return (job, round_name), "status", ()
    raise ValueError("unknown or incomplete event")


def event_rows(path, invalid, *, worker_intervals=False):
    for line in lines(path):
        stamp = None
        try:
            raw_stamp, payload = line.split(maxsplit=1)
            stamp = timestamp(raw_stamp)
            key, event, labels = parse_event(payload, worker_intervals=worker_intervals)
            yield stamp, key, event, labels
        except (ValueError, KeyError, OverflowError):
            invalid[stamp] += 1


def read_events(path, invalid):
    events = list(event_rows(path, invalid))
    jobs = {}
    fixes = []
    active = {}
    for stamp, key, event, labels in sorted(events, key=lambda event: event[0]):
        if event == "start":
            if key in active:
                invalid[stamp] += 1
            else:
                active[key] = Run(stamp, None, *labels)
        elif event == "end" and key in active:
            run = active.pop(key)
            completed = Run(run.start, stamp, run.runner, run.model)
            if key[1] is None:
                jobs[key[0]] = completed
            else:
                fixes.append(completed)
    for (job, round_name), run in active.items():
        if round_name is None:
            jobs[job] = run
        else:
            fixes.append(run)
    return jobs, fixes, max((event[0] for event in events), default=None)


def durations(runs):
    return sorted((run.end - run.start).total_seconds() for run in runs if run.end is not None)


def summarize_jobs(jobs):
    groups = defaultdict(list)
    for job in jobs:
        groups[job.runner, job.model].append(job)
    return [
        {
            "runner": runner,
            "model": model,
            "jobs_started": len(runs),
            "outcomes": dict(Counter(run.outcome for run in runs if run.outcome is not None)),
        }
        for (runner, model), runs in sorted(groups.items())
    ]


def summarize_fixes(fixes):
    groups = defaultdict(list)
    for fix in fixes:
        groups[fix.runner, fix.model].append(fix)
    return [
        {
            "runner": runner,
            "model": model,
            "rounds_started": len(runs),
            "median_duration_seconds": median(times) if (times := durations(runs)) else None,
        }
        for (runner, model), runs in sorted(groups.items())
    ]


def concurrency(start, end, runs, observed_through):
    changes = Counter()
    for run in runs:
        left = max(start, run.start)
        run_end = (
            run.end
            if run.end is not None
            else min(observed_through, run.start + UNFINISHED_RUN_CAP)
        )
        right = min(end, run_end)
        if left < right:
            changes[left] += 1
            changes[right] -= 1

    previous = start
    active = peak = 0
    run_seconds = 0
    for stamp, change in sorted(changes.items()):
        run_seconds += active * (stamp - previous).total_seconds()
        active += change
        peak = max(peak, active)
        previous = stamp
    return {"peak": peak, "average": run_seconds / (end - start).total_seconds()}


def summarize(start, end, jobs, fixes, invalid, observed_through, zone, include_undated=False):
    started_jobs = [job for job in jobs if start <= job.start < end]
    started_fixes = [fix for fix in fixes if start <= fix.start < end]
    wall_times = durations(started_jobs)
    return {
        "start": start.astimezone(zone).isoformat(),
        "end": end.astimezone(zone).isoformat(),
        "jobs_started": len(started_jobs),
        "jobs_by_runner_model": summarize_jobs(started_jobs),
        "job_wall_time_seconds": {
            "median": median(wall_times) if wall_times else None,
            "p90": wall_times[math.ceil(0.9 * len(wall_times)) - 1] if wall_times else None,
        },
        "fix_rounds_started": len(started_fixes),
        "fix_rounds_by_runner_model": summarize_fixes(started_fixes),
        "concurrency": concurrency(start, end, (*jobs, *fixes), observed_through),
        "unparsed_lines": sum(count for stamp, count in invalid.items() if stamp is not None and start <= stamp < end)
        + (invalid[None] if include_undated else 0),
    }


def accounting(batch, start, end, merged_prs, jobs, fixes):
    """Report spend by model for the same cohort as the window activity report."""
    model_totals = {}
    merged_totals = {}
    merged_by_model = defaultdict(set)
    parent_prs = {}
    for filename in (OUTCOMES_FILE, "rounds.jsonl"):
        for line in lines(batch / filename):
            try:
                row = json.loads(line)
                started = timestamp(row["started_at"])
                job, runner, model = (row[key] for key in ("job", "runner", "model"))
                if not all(isinstance(value, str) and value for value in (job, runner, model)):
                    continue
            except (ValueError, KeyError, TypeError, OverflowError):
                continue
            pr = row.get("pr")
            if filename == OUTCOMES_FILE and isinstance(pr, str):
                parent_prs[job] = pr
            elif filename != OUTCOMES_FILE and not (isinstance(pr, str) and pr):
                pr = parent_prs.get(job)
            if not start <= started < end:
                continue
            label = (runner, model)
            merged = isinstance(pr, str) and pr in merged_prs
            if merged:
                merged_by_model[label].add(pr)
            if not any(key in row for key in ("tokens_in", "tokens_out", "quota_delta")):
                continue
            total = model_totals.setdefault(label, {
                "tokens_in": None, "tokens_out": None, "quota_delta": Counter(),
                "estimated_runs": 0,
            })
            for key in ("tokens_in", "tokens_out"):
                value = row.get(key)
                if type(value) is int and value >= 0:
                    total[key] = (total[key] or 0) + value
            if row.get("estimated") is True:
                total["estimated_runs"] += 1
                continue
            raw_quota = row.get("quota_delta")
            quota = {
                key: value for key, value in raw_quota.items()
                if type(value) in (float, int) and 0 <= value < math.inf
            } if isinstance(raw_quota, dict) else {}
            total["quota_delta"].update(quota)
            if merged and quota:
                merged_totals.setdefault((pr, runner, model), Counter()).update(quota)

    job_counts = Counter((job.runner, job.model) for job in jobs if start <= job.start < end)
    fix_counts = Counter((fix.runner, fix.model) for fix in fixes if start <= fix.start < end)
    by_model = []
    for (runner, model), total in sorted(model_totals.items()):
        matching = [quota for (_, r, m), quota in merged_totals.items() if (r, m) == (runner, model)]
        windows = {key for quota in matching for key in quota}
        by_model.append({
            "runner": runner, "model": model, "jobs": job_counts[runner, model],
            "fix_rounds": fix_counts[runner, model], "merged_prs": len(merged_by_model[runner, model]), **total,
            "median_quota_per_merged_pr": {
                key: median(quota[key] for quota in matching if key in quota) for key in sorted(windows)
            },
        })
    return {
        "by_model": by_model,
        "by_merged_pr": [
            {"pr": pr, "runner": runner, "model": model, "quota_delta": quota}
            for (pr, runner, model), quota in sorted(merged_totals.items())
        ],
    }


def optional_timestamp(value):
    if value is None or value == "":
        return None
    try:
        return timestamp(value)
    except (ValueError, OverflowError):
        return None


def pr_number_from_url(url):
    if not isinstance(url, str):
        return None
    match = re.search(r"/pull/([0-9]+)(?:[/?#].*)?$", url)
    return int(match.group(1)) if match else None


def pr_repository(url):
    """Return the "owner/repo" part of a pull-request URL, or None when it has none."""
    if not isinstance(url, str):
        return None
    match = re.fullmatch(r"(?:https?://[^/]+/)?([^/?#]+/[^/?#]+)/pull/[0-9]+(?:[/?#].*)?", url)
    return match.group(1) if match else None


def read_github_data(path):
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ValueError(f"invalid GitHub data JSON in {path}: {error}") from error
    if isinstance(payload, dict) and isinstance(payload.get("prs"), list):
        records = payload["prs"]
    elif isinstance(payload, list):
        records = payload
    else:
        raise ValueError(f"GitHub data in {path} must be a list or an object with a 'prs' list")
    parsed = []
    for row in records:
        if not isinstance(row, dict):
            raise ValueError(f"GitHub data entry in {path} must be an object")
        pr_url = row.get("pr") if isinstance(row.get("pr"), str) and row.get("pr") else None
        number = row.get("number")
        if type(number) is not int:
            number = pr_number_from_url(pr_url)
        if pr_url is None and number is None:
            continue
        parsed.append({
            "pr": pr_url or f"#{number}",
            "number": number,
            "candidate_ready_at": optional_timestamp(row.get("candidate_ready_at")),
            "created_at": optional_timestamp(row.get("created_at")),
            "checks_completed_at": optional_timestamp(row.get("checks_completed_at")),
            "independent_review_at": optional_timestamp(row.get("independent_review_at")),
            "orchestrator_action_at": optional_timestamp(row.get("orchestrator_action_at")),
            "owner_wait_started_at": optional_timestamp(row.get("owner_wait_started_at")),
            "owner_wait_ended_at": optional_timestamp(row.get("owner_wait_ended_at")),
            "owner_wait_seconds": row.get("owner_wait_seconds"),
            "merged_at": optional_timestamp(row.get("merged_at")),
        })
    return parsed


def _read_batch_timing(batch):
    job_outcomes = {}
    for line in lines(batch / OUTCOMES_FILE):
        try:
            row = json.loads(line)
            started = timestamp(row["started_at"])
            finished = timestamp(row["finished_at"])
            job = row["job"]
            if finished < started or not (isinstance(job, str) and job):
                continue
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
        pr = row.get("pr") if isinstance(row.get("pr"), str) and row.get("pr") else None
        job_outcomes[job] = {
            "job": job,
            "runner": row.get("runner"),
            "model": row.get("model"),
            "started_at": started,
            "finished_at": finished,
            "pr": pr,
        }

    dispatch_times = {}
    event_starts = {}
    event_fix_durations = defaultdict(list)
    active_fixes = {}
    for line in lines(batch / EVENTS_FILE):
        try:
            raw_stamp, payload = line.split(maxsplit=1)
            stamp = timestamp(raw_stamp)
            parts = payload.split()
            job = parts[0]
            rest = parts[1:]
            if rest and re.fullmatch(r"#[0-9]+", rest[0]):
                rest = rest[1:]
            if not rest:
                continue
            if rest[0].startswith("{"):
                action = json.loads(" ".join(rest)).get("action")
                if action == "dispatch" and job not in dispatch_times:
                    dispatch_times[job] = stamp
                continue
            if rest[0] == "start":
                if job not in event_starts:
                    event_starts[job] = stamp
                continue
            round_name = rest[0]
            if len(rest) >= 2 and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", round_name):
                if rest[1] == "start":
                    active_fixes[(job, round_name)] = stamp
                elif rest[1] == "end" and (job, round_name) in active_fixes:
                    fix_start = active_fixes.pop((job, round_name))
                    if stamp >= fix_start:
                        event_fix_durations[job].append((fix_start, (stamp - fix_start).total_seconds()))
        except (ValueError, KeyError, TypeError, OverflowError):
            continue

    rounds_by_pr = defaultdict(list)
    rounds_by_job = defaultdict(list)
    for line in lines(batch / ROUNDS_FILE):
        try:
            row = json.loads(line)
            started = timestamp(row["started_at"])
            finished = timestamp(row["finished_at"])
            job = row["job"]
            if finished < started or not (isinstance(job, str) and job):
                continue
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
        duration = (finished - started).total_seconds()
        pr = row.get("pr") if isinstance(row.get("pr"), str) and row.get("pr") else None
        if pr is None and job in job_outcomes:
            pr = job_outcomes[job]["pr"]
        if pr:
            rounds_by_pr[pr].append((started, duration))
        rounds_by_job[job].append((started, duration))

    return job_outcomes, dispatch_times, event_starts, event_fix_durations, rounds_by_pr, rounds_by_job


def _aggregate_phases(entries):
    summary = {}
    for phase in LEAD_TIME_PHASES:
        values = sorted(
            entry["phases"][phase]
            for entry in entries
            if entry["phases"][phase] is not None
        )
        summary[phase] = {
            "count": len(values),
            "median": median(values) if values else None,
            "p90": values[math.ceil(0.9 * len(values)) - 1] if values else None,
            "sum": sum(values),
        }
    return summary


def lead_time(batch, start, night, end, github_records):
    (
        job_outcomes,
        dispatch_times,
        event_starts,
        event_fix_durations,
        rounds_by_pr,
        rounds_by_job,
    ) = _read_batch_timing(batch)

    gh_by_url = {rec["pr"]: rec for rec in github_records}
    matched_gh = set()
    by_pr = []

    def github_record(pr_url):
        record = gh_by_url.get(pr_url)
        number = pr_number_from_url(pr_url)
        if record is not None or number is None:
            return record
        repository = pr_repository(pr_url)
        for candidate in github_records:
            # A number-only record carries no repository identity, so it can
            # belong to this PR. A record that names another repository is a
            # different PR that happens to share the number.
            if candidate["number"] == number and (
                repository is None or pr_repository(candidate["pr"]) in (None, repository)
            ):
                return candidate
        return None

    def build_entry(pr_url, job_rec, gh_rec):
        job_name = job_rec["job"] if job_rec else None
        job_start = job_rec["started_at"] if job_rec else None
        job_end = job_rec["finished_at"] if job_rec else None
        dispatch_at = dispatch_times.get(job_name) if job_name else None
        event_start_at = event_starts.get(job_name) if job_name else None

        candidate_ready_at = gh_rec["candidate_ready_at"] if gh_rec else None
        created_at = gh_rec["created_at"] if gh_rec else None
        checks_completed_at = gh_rec["checks_completed_at"] if gh_rec else None
        independent_review_at = gh_rec["independent_review_at"] if gh_rec else None
        orchestrator_action_at = gh_rec["orchestrator_action_at"] if gh_rec else None
        owner_wait_started_at = gh_rec["owner_wait_started_at"] if gh_rec else None
        owner_wait_ended_at = gh_rec["owner_wait_ended_at"] if gh_rec else None
        owner_wait_raw = gh_rec["owner_wait_seconds"] if gh_rec else None
        merged_at = gh_rec["merged_at"] if gh_rec else None

        fix_items = rounds_by_pr.get(pr_url) or (
            rounds_by_job.get(job_name) if job_name else None
        ) or (
            event_fix_durations.get(job_name) if job_name else None
        ) or []
        earliest_fix_start = min((item[0] for item in fix_items), default=None)
        fix_seconds = sum(item[1] for item in fix_items)

        queue = None
        if candidate_ready_at is not None and job_start is not None:
            queue = max(0.0, (job_start - candidate_ready_at).total_seconds())
        elif dispatch_at is not None and event_start_at is not None:
            queue = max(0.0, (event_start_at - dispatch_at).total_seconds())

        executor_run = (
            (job_end - job_start).total_seconds()
            if job_start is not None and job_end is not None
            else None
        )
        ci_wait = (
            (checks_completed_at - created_at).total_seconds()
            if created_at is not None and checks_completed_at is not None and checks_completed_at >= created_at
            else None
        )
        independent_review_wait = (
            (independent_review_at - created_at).total_seconds()
            if created_at is not None and independent_review_at is not None and independent_review_at >= created_at
            else None
        )
        ready_points = [t for t in (checks_completed_at, independent_review_at) if t is not None]
        ready_at = max(ready_points) if ready_points else None
        action_points = [
            t for t in (orchestrator_action_at, earliest_fix_start, owner_wait_started_at, merged_at)
            if t is not None and (ready_at is None or t >= ready_at)
        ]
        first_action = min(action_points) if action_points else None
        orchestrator_review_wait = (
            (first_action - ready_at).total_seconds()
            if ready_at is not None and first_action is not None
            else None
        )

        owner_wait = None
        if type(owner_wait_raw) in (int, float) and math.isfinite(owner_wait_raw) and owner_wait_raw >= 0:
            owner_wait = float(owner_wait_raw)
        elif owner_wait_started_at is not None:
            owner_end = owner_wait_ended_at or merged_at
            if owner_end is not None and owner_end >= owner_wait_started_at:
                owner_wait = (owner_end - owner_wait_started_at).total_seconds()
        elif gh_rec is not None:
            owner_wait = 0.0

        origin_points = [
            t for t in (candidate_ready_at, dispatch_at, job_start, created_at)
            if t is not None
        ]
        origin = min(origin_points) if origin_points else None
        total = (
            (merged_at - origin).total_seconds()
            if origin is not None and merged_at is not None and merged_at >= origin
            else None
        )

        anchor = job_start or created_at or start
        shift = "day" if anchor < night else "night"
        return {
            "pr": pr_url,
            "job": job_name,
            "runner": job_rec["runner"] if job_rec else None,
            "model": job_rec["model"] if job_rec else None,
            "shift": shift,
            "fix_round_count": len(fix_items),
            "phases": {
                "queue": queue,
                "executor_run": executor_run,
                "ci_wait": ci_wait,
                "independent_review_wait": independent_review_wait,
                "orchestrator_review_wait": orchestrator_review_wait,
                "fix_rounds": fix_seconds,
                "owner_wait": owner_wait,
                "total": total,
            },
        }

    for job_rec in job_outcomes.values():
        pr_url = job_rec["pr"]
        if not pr_url or not (start <= job_rec["started_at"] < end):
            continue
        gh_rec = github_record(pr_url)
        if gh_rec is not None:
            matched_gh.add(gh_rec["pr"])
        by_pr.append(build_entry(pr_url, job_rec, gh_rec))

    for gh_rec in github_records:
        if gh_rec["pr"] in matched_gh:
            continue
        created_at = gh_rec["created_at"]
        if created_at is not None and start <= created_at < end:
            by_pr.append(build_entry(gh_rec["pr"], None, gh_rec))

    by_pr.sort(key=lambda item: item["pr"])
    return {
        "by_pr": by_pr,
        "summary": _aggregate_phases(by_pr),
        "by_shift": {
            "day": _aggregate_phases([item for item in by_pr if item["shift"] == "day"]),
            "night": _aggregate_phases([item for item in by_pr if item["shift"] == "night"]),
            "window": _aggregate_phases(by_pr),
        },
    }


def report(batch, window, merged_prs=(), github_records=None):
    if not batch.is_dir():
        raise ValueError(f"batch directory does not exist: {batch}")
    zone = ZoneInfo("Europe/Istanbul")
    tomorrow = window + timedelta(days=1)
    start = datetime.combine(window, time(8), zone).astimezone(timezone.utc)
    night = datetime.combine(window, time(17), zone).astimezone(timezone.utc)
    end = datetime.combine(tomorrow, time(8), zone).astimezone(timezone.utc)
    invalid = Counter()
    outcomes = read_outcomes(batch / OUTCOMES_FILE, invalid)
    jobs, fixes, last_event = read_events(batch / EVENTS_FILE, invalid)
    jobs.update(outcomes)
    observed_through = max((run.end for run in outcomes.values()), default=start)
    if last_event is not None:
        observed_through = max(observed_through, last_event)

    def period(left, right, include_undated=False):
        return summarize(left, right, jobs.values(), fixes, invalid, observed_through, zone, include_undated)

    hour = timedelta(hours=1)
    hour_starts = (start + i * hour for i in range((end - start) // hour))
    result = {
        "window": window.isoformat(),
        "timezone": zone.key,
        "shifts": {"day": period(start, night), "night": period(night, end), "window": period(start, end, True)},
        "hours": [period(stamp, stamp + hour) for stamp in hour_starts],
        "undated_unparsed_lines": invalid[None],
    }
    spend = accounting(batch, start, end, merged_prs, jobs.values(), fixes)
    if spend["by_model"]:
        result["accounting"] = spend
    if github_records is not None:
        result["lead_time"] = lead_time(batch, start, night, end, github_records)
    return result


def markdown(data):
    def duration(value):
        return "—" if value is None else f"{value:g}"

    def row(label, bucket):
        wall = bucket["job_wall_time_seconds"]
        parallel = bucket["concurrency"]
        return (
            f"| {label} | {bucket['jobs_started']} | {duration(wall['median'])} | {duration(wall['p90'])} "
            f"| {bucket['fix_rounds_started']} | {parallel['peak']} | {parallel['average']:.3f} "
            f"| {bucket['unparsed_lines']} |"
        )

    shifts = list(data["shifts"].items())
    hours = [(bucket["start"], bucket) for bucket in data["hours"]]
    output = [
        f"# Kovan run statistics for {data['window']} ({data['timezone']})",
        "",
        f"Undated unparsed lines included in the window total: {data['undated_unparsed_lines']}",
    ]
    for title, buckets in (("Shifts", shifts), ("Hours", hours)):
        output.extend([
            "", f"## {title}", "",
            "| Period | Jobs | Median job seconds | P90 job seconds | Fix rounds | Peak concurrency | Average concurrency | Unparsed lines |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
            *(row(label, bucket) for label, bucket in buckets),
        ])

    output.extend([
        "", "## Jobs by runner and model", "",
        "| Period | Runner | Model | Jobs | Outcomes |",
        "|---|---|---|---:|---|",
    ])
    for label, bucket in shifts + hours:
        for group in bucket["jobs_by_runner_model"]:
            outcomes = ", ".join(f"{key}: {count}" for key, count in sorted(group["outcomes"].items()))
            output.append(f"| {label} | {group['runner']} | {group['model']} | {group['jobs_started']} | {outcomes or '—'} |")

    output.extend([
        "", "## Fix rounds by runner and model", "",
        "| Period | Runner | Model | Fix rounds | Median duration seconds |",
        "|---|---|---|---:|---:|",
    ])
    for label, bucket in shifts + hours:
        for group in bucket["fix_rounds_by_runner_model"]:
            output.append(
                f"| {label} | {group['runner']} | {group['model']} | {group['rounds_started']} "
                f"| {duration(group['median_duration_seconds'])} |"
            )
    if "accounting" in data:
        output.extend([
            "", "## Measured spend by runner and model", "",
            "| Runner | Model | Jobs | Merged PRs | Fix rounds | tokens_in | tokens_out | Median quota per merged PR (pp) |",
            "|---|---|---:|---:|---:|---:|---:|---|",
        ])
        for row in data["accounting"]["by_model"]:
            tokens_in, tokens_out = (row[key] if row[key] is not None else "?"
                                     for key in ("tokens_in", "tokens_out"))
            quota = ", ".join(f"{key}: {value:g}" for key, value in row["median_quota_per_merged_pr"].items())
            output.append(
                f"| {row['runner']} | {row['model']} | {row['jobs']} | {row['merged_prs']} | "
                f"{row['fix_rounds']} | {tokens_in} | {tokens_out} | {quota or '—'} |"
            )
    if "lead_time" in data:
        output.extend([
            "", "## Lead-time phases", "",
            "| Phase | PRs | Median seconds | P90 seconds | Sum seconds |",
            "|---|---:|---:|---:|---:|",
        ])
        for phase in LEAD_TIME_PHASES:
            stats_row = data["lead_time"]["summary"][phase]
            output.append(
                f"| {phase} | {stats_row['count']} | {duration(stats_row['median'])} "
                f"| {duration(stats_row['p90'])} | {stats_row['sum']:g} |"
            )
    return "\n".join(output)


def _prom_escape(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _prom_labels(pairs):
    return ",".join(f'{key}="{_prom_escape(value)}"' for key, value in pairs)


def _prom_number(value):
    formatted = f"{float(value):.6f}".rstrip("0").rstrip(".")
    return formatted if formatted and formatted != "-0" else "0"


def prometheus(data, concurrency_cap=DEFAULT_CONCURRENCY_CAP):
    window = data["window"]
    shifts = data["shifts"]
    shift_order = ("day", "night", "window")
    out = [
        "# HELP kovan_window_jobs_started Kovan jobs started in the window or shift.",
        "# TYPE kovan_window_jobs_started gauge",
    ]
    for shift in shift_order:
        labels = _prom_labels((("window", window), ("shift", shift)))
        out.append(f"kovan_window_jobs_started{{{labels}}} {shifts[shift]['jobs_started']}")

    out.extend([
        "# HELP kovan_window_jobs_by_runner_model Kovan jobs started by runner and model.",
        "# TYPE kovan_window_jobs_by_runner_model gauge",
    ])
    for shift in shift_order:
        for group in shifts[shift]["jobs_by_runner_model"]:
            labels = _prom_labels((
                ("window", window),
                ("shift", shift),
                ("runner", group["runner"]),
                ("model", group["model"]),
            ))
            out.append(f"kovan_window_jobs_by_runner_model{{{labels}}} {group['jobs_started']}")

    out.extend([
        "# HELP kovan_window_jobs_by_outcome Kovan jobs by runner, model and outcome.",
        "# TYPE kovan_window_jobs_by_outcome gauge",
    ])
    for shift in shift_order:
        for group in shifts[shift]["jobs_by_runner_model"]:
            for outcome, count in sorted(group["outcomes"].items()):
                labels = _prom_labels((
                    ("window", window),
                    ("shift", shift),
                    ("runner", group["runner"]),
                    ("model", group["model"]),
                    ("outcome", outcome),
                ))
                out.append(f"kovan_window_jobs_by_outcome{{{labels}}} {count}")

    out.extend([
        "# HELP kovan_window_job_wall_time_seconds Kovan job wall time summary in seconds.",
        "# TYPE kovan_window_job_wall_time_seconds gauge",
    ])
    for shift in shift_order:
        for stat_name in ("median", "p90"):
            val = shifts[shift]["job_wall_time_seconds"][stat_name]
            if val is not None:
                labels = _prom_labels((("window", window), ("shift", shift), ("stat", stat_name)))
                out.append(f"kovan_window_job_wall_time_seconds{{{labels}}} {_prom_number(val)}")

    out.extend([
        "# HELP kovan_window_fix_rounds_started Kovan fix rounds started in the window or shift.",
        "# TYPE kovan_window_fix_rounds_started gauge",
    ])
    for shift in shift_order:
        labels = _prom_labels((("window", window), ("shift", shift)))
        out.append(f"kovan_window_fix_rounds_started{{{labels}}} {shifts[shift]['fix_rounds_started']}")

    out.extend([
        "# HELP kovan_window_fix_rounds_by_runner_model Kovan fix rounds started by runner and model.",
        "# TYPE kovan_window_fix_rounds_by_runner_model gauge",
    ])
    for shift in shift_order:
        for group in shifts[shift]["fix_rounds_by_runner_model"]:
            labels = _prom_labels((
                ("window", window),
                ("shift", shift),
                ("runner", group["runner"]),
                ("model", group["model"]),
            ))
            out.append(f"kovan_window_fix_rounds_by_runner_model{{{labels}}} {group['rounds_started']}")

    out.extend([
        "# HELP kovan_window_concurrency_peak Peak concurrent Kovan jobs and fix rounds.",
        "# TYPE kovan_window_concurrency_peak gauge",
    ])
    for shift in shift_order:
        labels = _prom_labels((("window", window), ("shift", shift)))
        out.append(f"kovan_window_concurrency_peak{{{labels}}} {shifts[shift]['concurrency']['peak']}")

    out.extend([
        "# HELP kovan_window_concurrency_average Average concurrent Kovan jobs and fix rounds.",
        "# TYPE kovan_window_concurrency_average gauge",
    ])
    for shift in shift_order:
        labels = _prom_labels((("window", window), ("shift", shift)))
        out.append(
            f"kovan_window_concurrency_average{{{labels}}} "
            f"{_prom_number(shifts[shift]['concurrency']['average'])}"
        )

    out.extend([
        "# HELP kovan_window_concurrency_cap Configured Kovan concurrency cap.",
        "# TYPE kovan_window_concurrency_cap gauge",
        f'kovan_window_concurrency_cap{{window="{_prom_escape(window)}"}} {concurrency_cap}',
    ])

    if "lead_time" in data:
        by_shift = data["lead_time"]["by_shift"]
        out.extend([
            "# HELP kovan_window_lead_time_seconds_sum Total lead-time seconds across PRs by phase.",
            "# TYPE kovan_window_lead_time_seconds_sum gauge",
        ])
        for shift in shift_order:
            for phase in LEAD_TIME_PHASES:
                labels = _prom_labels((("window", window), ("shift", shift), ("phase", phase)))
                out.append(
                    f"kovan_window_lead_time_seconds_sum{{{labels}}} "
                    f"{_prom_number(by_shift[shift][phase]['sum'])}"
                )

        out.extend([
            "# HELP kovan_window_lead_time_seconds_median Median PR lead-time seconds by phase.",
            "# TYPE kovan_window_lead_time_seconds_median gauge",
        ])
        for shift in shift_order:
            for phase in LEAD_TIME_PHASES:
                val = by_shift[shift][phase]["median"]
                if val is not None:
                    labels = _prom_labels((("window", window), ("shift", shift), ("phase", phase)))
                    out.append(f"kovan_window_lead_time_seconds_median{{{labels}}} {_prom_number(val)}")

        out.extend([
            "# HELP kovan_window_lead_time_seconds_p90 P90 PR lead-time seconds by phase.",
            "# TYPE kovan_window_lead_time_seconds_p90 gauge",
        ])
        for shift in shift_order:
            for phase in LEAD_TIME_PHASES:
                val = by_shift[shift][phase]["p90"]
                if val is not None:
                    labels = _prom_labels((("window", window), ("shift", shift), ("phase", phase)))
                    out.append(f"kovan_window_lead_time_seconds_p90{{{labels}}} {_prom_number(val)}")

        out.extend([
            "# HELP kovan_window_lead_time_prs Number of PRs with a measured lead-time phase.",
            "# TYPE kovan_window_lead_time_prs gauge",
        ])
        for shift in shift_order:
            for phase in LEAD_TIME_PHASES:
                labels = _prom_labels((("window", window), ("shift", shift), ("phase", phase)))
                out.append(f"kovan_window_lead_time_prs{{{labels}}} {by_shift[shift][phase]['count']}")

    return "\n".join(out) + "\n"


def _atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False)
    temporary_path = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def write_prometheus(path, data):
    _atomic_write(path, prometheus(data))


def write_summary(directory, data, github_data_name=None):
    generated_from = {"outcomes": OUTCOMES_FILE, "events": EVENTS_FILE}
    if github_data_name is not None:
        generated_from["rounds"] = ROUNDS_FILE
        generated_from["github_data"] = github_data_name
    summary = {
        "schema_version": 1,
        "generated_from": generated_from,
        **data,
    }
    _atomic_write(directory / f"{data['window']}.json", json.dumps(summary, sort_keys=True, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch_dir", type=Path)
    parser.add_argument("--window", required=True, metavar="YYYY-MM-DD")
    parser.add_argument("--json", action="store_true", help="print JSON instead of Markdown")
    parser.add_argument("--summary-dir", type=Path, metavar="DIR", help="save the window summary as JSON in DIR")
    parser.add_argument("--merged-prs", type=Path, help="file of confirmed merged PR URLs, one per line")
    parser.add_argument("--github-data", type=Path, metavar="FILE", help="PR timeline JSON from fetch-pr-timeline.sh")
    parser.add_argument("--prom-out", type=Path, metavar="FILE", help="write Prometheus text exposition metrics to FILE")
    args = parser.parse_args()
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", args.window):
            raise ValueError("--window must use YYYY-MM-DD")
        merged_prs = set(args.merged_prs.read_text(encoding="utf-8").split()) if args.merged_prs else set()
        github_records = read_github_data(args.github_data) if args.github_data is not None else None
        data = report(args.batch_dir, date.fromisoformat(args.window), merged_prs, github_records)
        if args.summary_dir is not None:
            write_summary(
                args.summary_dir,
                data,
                args.github_data.name if args.github_data is not None else None,
            )
        if args.prom_out is not None:
            write_prometheus(args.prom_out, data)
    except (ValueError, OSError, OverflowError) as error:
        parser.error(str(error))
    print(json.dumps(data, sort_keys=True) if args.json else markdown(data))


if __name__ == "__main__":
    main()
