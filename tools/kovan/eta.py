#!/usr/bin/env python3
"""Estimate Kovan batch finish times from default phase durations."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
import heapq
import json
from pathlib import Path
import sys
from typing import Sequence


DEFAULT_PHASE_MINUTES = {
    "executor": {
        "mechanical": (5, 8),
        "docs": (6, 10),
        "code": (8, 15),
        "judgment": (12, 25),
    },
    "ci": (9, 14),
    "titiz": (3, 8),
    "orchestrator_review": {
        "low": (5, 8),
        "medium": (8, 12),
        "high": (12, 20),
        "critical": (15, 25),
    },
}

DAY_SHIFT_START = time(5, 0)
DAY_SHIFT_END = time(14, 0)
DAY_SHIFT_RISKS = frozenset({"high", "critical"})


class PlanError(ValueError):
    """Raised when the plan file or CLI options are invalid."""


@dataclass(frozen=True)
class PlanItem:
    item_id: str
    task_class: str
    risk: str
    depends_on: tuple[str, ...]
    order: int


@dataclass(frozen=True)
class ScheduledItem:
    item_id: str
    start: datetime
    finish: datetime


def parse_iso_utc(value: str, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise PlanError(f"invalid {label} timestamp: {value!r}")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PlanError(f"invalid {label} timestamp {value!r}: {exc}") from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def align_to_day_shift(moment: datetime) -> datetime:
    utc_moment = moment.astimezone(timezone.utc)
    clock = utc_moment.timetz().replace(tzinfo=None)
    if DAY_SHIFT_START <= clock < DAY_SHIFT_END:
        return utc_moment
    shift_date = utc_moment.date()
    if clock >= DAY_SHIFT_END:
        shift_date += timedelta(days=1)
    return datetime.combine(shift_date, DAY_SHIFT_START, tzinfo=timezone.utc)


def load_plan(path: Path) -> list[PlanItem]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PlanError(f"cannot read plan {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise PlanError(f"invalid JSON in plan {path}: {exc}") from exc

    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        raise PlanError("plan must be a JSON object with an 'items' list")

    valid_classes = DEFAULT_PHASE_MINUTES["executor"]
    valid_risks = DEFAULT_PHASE_MINUTES["orchestrator_review"]

    items: list[PlanItem] = []
    seen_ids: set[str] = set()
    for index, entry in enumerate(raw["items"]):
        if not isinstance(entry, dict):
            raise PlanError(f"item at index {index} must be an object")

        item_id = entry.get("id")
        if not isinstance(item_id, str) or not item_id.strip():
            raise PlanError(f"item at index {index} must have a non-empty string 'id'")
        if item_id in seen_ids:
            raise PlanError(f"duplicate item id: {item_id}")
        seen_ids.add(item_id)

        task_class = entry.get("class")
        if not isinstance(task_class, str) or task_class not in valid_classes:
            allowed = ", ".join(sorted(valid_classes))
            raise PlanError(
                f"item {item_id!r} has unknown class {task_class!r} (expected one of: {allowed})"
            )

        risk = entry.get("risk")
        if not isinstance(risk, str) or risk not in valid_risks:
            allowed = ", ".join(sorted(valid_risks))
            raise PlanError(
                f"item {item_id!r} has unknown risk {risk!r} (expected one of: {allowed})"
            )

        deps = entry.get("depends_on", [])
        if not isinstance(deps, list) or not all(isinstance(d, str) and d.strip() for d in deps):
            raise PlanError(f"item {item_id!r} field 'depends_on' must be a list of item ids")

        items.append(
            PlanItem(
                item_id=item_id,
                task_class=task_class,
                risk=risk,
                depends_on=tuple(deps),
                order=index,
            )
        )

    validate_dependencies(items)
    return items


def validate_dependencies(items: Sequence[PlanItem]) -> None:
    by_id = {item.item_id: item for item in items}
    for item in items:
        for dep in item.depends_on:
            if dep not in by_id:
                raise PlanError(f"item {item.item_id!r} depends on unknown item {dep!r}")

    # Detect cycles using 3-color DFS to report a concrete cycle path.
    state: dict[str, int] = {}  # 0/absent=unvisited, 1=visiting, 2=done
    stack: list[str] = []

    def visit(node_id: str) -> None:
        state[node_id] = 1
        stack.append(node_id)
        for dep in by_id[node_id].depends_on:
            dep_state = state.get(dep, 0)
            if dep_state == 1:
                cycle_start = stack.index(dep)
                cycle = " -> ".join(stack[cycle_start:] + [dep])
                raise PlanError(f"dependency cycle detected: {cycle}")
            if dep_state == 0:
                visit(dep)
        stack.pop()
        state[node_id] = 2

    for item in items:
        if state.get(item.item_id, 0) == 0:
            visit(item.item_id)


def phase_minutes(item: PlanItem, quantile_index: int) -> tuple[int, int]:
    """Return (executor_minutes, total_minutes) for p50 (0) or p90 (1)."""
    exec_min = DEFAULT_PHASE_MINUTES["executor"][item.task_class][quantile_index]
    ci_min = DEFAULT_PHASE_MINUTES["ci"][quantile_index]
    titiz_min = DEFAULT_PHASE_MINUTES["titiz"][quantile_index]
    review_min = DEFAULT_PHASE_MINUTES["orchestrator_review"][item.risk][quantile_index]
    return exec_min, exec_min + ci_min + titiz_min + review_min


def schedule_plan(
    items: Sequence[PlanItem],
    start: datetime,
    slots: int,
    quantile_index: int,
    dispatch_order: Sequence[str] | None = None,
) -> dict[str, ScheduledItem]:
    """Schedule items for one quantile.

    Ready items are normally picked by earliest effective start. When
    ``dispatch_order`` is given, that exact sequence is used instead, so a
    second run (for example p90 after p50) keeps the same sequence and its
    per-item finishes cannot undercut the first run.
    """
    if slots < 1:
        raise PlanError(f"--slots must be at least 1, got {slots}")

    if dispatch_order is not None:
        known = {item.item_id for item in items}
        if len(dispatch_order) != len(known) or set(dispatch_order) != known:
            raise PlanError("dispatch order must list every plan item exactly once")

    slot_heap = [start] * slots
    heapq.heapify(slot_heap)

    remaining = {item.item_id: item for item in items}
    scheduled: dict[str, ScheduledItem] = {}
    order_iter = iter(dispatch_order) if dispatch_order is not None else None

    while remaining:
        earliest_slot = slot_heap[0]
        if order_iter is not None:
            chosen = remaining[next(order_iter)]
            pending = [dep for dep in chosen.depends_on if dep not in scheduled]
            if pending:
                raise PlanError(
                    f"dispatch order schedules {chosen.item_id!r} "
                    f"before its dependency {pending[0]!r}"
                )
            ready_time = max(
                (scheduled[dep].finish for dep in chosen.depends_on),
                default=start,
            )
            item_start = max(ready_time, earliest_slot)
        else:
            ready: list[tuple[datetime, int, PlanItem]] = []
            for item in remaining.values():
                if all(dep in scheduled for dep in item.depends_on):
                    ready_time = max(
                        (scheduled[dep].finish for dep in item.depends_on),
                        default=start,
                    )
                    effective_start = max(ready_time, earliest_slot)
                    ready.append((effective_start, item.order, item))

            ready.sort(key=lambda entry: (entry[0], entry[1]))
            item_start, _, chosen = ready[0]

        heapq.heappop(slot_heap)
        exec_min, total_min = phase_minutes(chosen, quantile_index)
        heapq.heappush(slot_heap, item_start + timedelta(minutes=exec_min))

        raw_finish = item_start + timedelta(minutes=total_min)
        item_finish = (
            align_to_day_shift(raw_finish)
            if chosen.risk in DAY_SHIFT_RISKS
            else raw_finish
        )

        scheduled[chosen.item_id] = ScheduledItem(
            item_id=chosen.item_id,
            start=item_start,
            finish=item_finish,
        )
        del remaining[chosen.item_id]

    return scheduled


def critical_path(
    items: Sequence[PlanItem],
    scheduled: dict[str, ScheduledItem],
) -> list[str]:
    if not items:
        return []
    by_id = {item.item_id: item for item in items}
    end_item = max(items, key=lambda item: (scheduled[item.item_id].finish, -item.order))

    path = [end_item.item_id]
    current = end_item
    while current.depends_on:
        prev_id = max(
            current.depends_on,
            key=lambda dep_id: (scheduled[dep_id].finish, -by_id[dep_id].order),
        )
        path.append(prev_id)
        current = by_id[prev_id]
    path.reverse()
    return path


def render_report(
    items: Sequence[PlanItem],
    p50: dict[str, ScheduledItem],
    p90: dict[str, ScheduledItem],
    start: datetime,
) -> str:
    headers = ("id", "start", "p50 finish", "p90 finish")
    rows = [
        (
            item.item_id,
            format_utc(p50[item.item_id].start),
            format_utc(p50[item.item_id].finish),
            format_utc(p90[item.item_id].finish),
        )
        for item in items
    ]
    widths = [
        max(len(headers[col]), *(len(row[col]) for row in rows)) if rows else len(headers[col])
        for col in range(len(headers))
    ]

    def fmt_row(values: Sequence[str]) -> str:
        return "  ".join(value.ljust(widths[col]) for col, value in enumerate(values)).rstrip()

    lines = [
        fmt_row(headers),
        fmt_row(tuple("-" * width for width in widths)),
    ]
    lines.extend(fmt_row(row) for row in rows)

    overall_p50 = max((entry.finish for entry in p50.values()), default=start)
    overall_p90 = max((entry.finish for entry in p90.values()), default=start)
    crit = critical_path(items, p50)

    lines.append("")
    lines.append(f"Overall p50 finish: {format_utc(overall_p50)}")
    lines.append(f"Overall p90 finish: {format_utc(overall_p90)}")
    lines.append(f"Critical path: {', '.join(crit) if crit else '(none)'}")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eta.py",
        description="Estimate Kovan batch finish times from default phase durations.",
    )
    parser.add_argument("plan", help="Path to plan JSON file.")
    parser.add_argument(
        "--start",
        default=None,
        help="Batch start timestamp (ISO 8601). Defaults to --now or current UTC time.",
    )
    parser.add_argument(
        "--slots",
        type=int,
        default=8,
        help="Number of concurrent executor slots (default: 8).",
    )
    parser.add_argument(
        "--now",
        default=None,
        help="Reference current timestamp (ISO 8601) for deterministic runs.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.slots < 1:
            raise PlanError(f"--slots must be at least 1, got {args.slots}")

        now = (
            parse_iso_utc(args.now, "--now")
            if args.now is not None
            else datetime.now(timezone.utc)
        )
        start = (
            parse_iso_utc(args.start, "--start")
            if args.start is not None
            else now
        )

        items = load_plan(Path(args.plan))
        p50 = schedule_plan(items, start=start, slots=args.slots, quantile_index=0)
        # Reuse the p50 dispatch sequence so p90 schedules the same items in the
        # same order and cannot finish an item before its p50 estimate.
        p90 = schedule_plan(
            items,
            start=start,
            slots=args.slots,
            quantile_index=1,
            dispatch_order=list(p50),
        )
    except PlanError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    sys.stdout.write(render_report(items, p50, p90, start))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
