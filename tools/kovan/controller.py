"""Inert dispatch planner: read a board snapshot and print a dispatch plan.

This slice never calls GitHub, kubectl or ``dispatch-job.sh``. Activation is an
Owner step; the CLI refuses to run without ``--dry-run``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from .routing import EXTERNAL_RUNNERS, MODELS, RUNNERS, quota_block
from .tiers import tier_for

READY_STATUSES = ("Todo", "Backlog")
BLOCKED_LABELS = ("owner-decision", "area:secrets", "risk:critical")
PRIORITIES = {f"P{rank}": rank for rank in range(4)}
REQUIRED_KEYS = ("allowed_files", "acceptance", "stop", "commit")
FENCE = re.compile(r"^(```+|~~~+)\s*([^\s`~]*)\s*$")
KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


def fenced_blocks(body):
    """Return the contents of each fenced block whose info string is kovan-scope."""
    blocks = []
    current = None
    marker = None
    for line in body.splitlines():
        match = FENCE.match(line.strip())
        if current is None:
            if match:
                current, marker = [], match.group(1)
                info = match.group(2)
            continue
        if match and match.group(1)[0] == marker[0] and not match.group(2):
            if info == "kovan-scope":
                blocks.append(current)
            current, marker, info = None, None, None
            continue
        current.append(line)
    return blocks


def parse_scope(lines):
    """Parse ``key: value`` lines and ``- item`` continuations."""
    fields = {}
    key = None
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if text.startswith("-"):
            if key is not None:
                fields[key].append(text[1:].strip())
            continue
        name, separator, value = text.partition(":")
        if separator and KEY.match(name.strip()):
            key = name.strip()
            fields.setdefault(key, [])
            if value.strip():
                fields[key].append(value.strip())
    return fields


def first(fields, key):
    values = fields.get(key) or []
    return values[0] if values else ""


def model_for_tier(tier):
    """Resolve a tier to the first external roster model at that tier."""
    for entry in MODELS.values():
        if entry["runner"] in EXTERNAL_RUNNERS and tier_for(entry["model"]) == tier:
            return {"runner": entry["runner"], "model": entry["model"]}
    return None


def evaluate(item):
    """Return ``(entry, None)`` for a ready item or ``(None, reason)``."""
    status = item.get("status")
    if status not in READY_STATUSES:
        label = str(status or "unknown").strip().lower().replace(" ", "-")
        return None, f"status:{label}"
    if item.get("has_open_pr"):
        return None, "open-pr"
    labels = item.get("labels") or []
    for label in labels:
        if label in BLOCKED_LABELS or label.startswith("requires:"):
            return None, f"label:{label}"
    priority = next((PRIORITIES[label] for label in labels if label in PRIORITIES), None)
    if priority is None:
        return None, "no-priority"

    blocks = fenced_blocks(item.get("body") or "")
    if not blocks:
        return None, "scope:missing"
    if len(blocks) > 1:
        return None, "scope:duplicate"
    fields = parse_scope(blocks[0])

    runner, model = first(fields, "runner"), first(fields, "model")
    if not (runner and model):
        tier = first(fields, "tier")
        if runner or model:
            # A tier must not replace the field the scope already wrote.
            if tier:
                return None, "incomplete runner/model in kovan-scope"
            missing = "runner" if not runner else "model"
            return None, f"scope:missing-key:{missing}"
        choice = model_for_tier(tier) if tier else None
        if choice is None:
            return None, "scope:missing-key:runner" if not tier else f"tier-unresolved:{tier}"
        runner, model = choice["runner"], choice["model"]
    for key in REQUIRED_KEYS:
        if not first(fields, key):
            return None, f"scope:missing-key:{key}"
    if runner not in RUNNERS:
        return None, f"unknown-runner:{runner}"

    content = "\n".join(blocks[0]).strip("\n")
    scope = f"{content}\nRefs {item['repo']}#{item['number']}"
    return {"item": item, "priority": priority, "runner": runner, "model": model, "scope": scope}, None


def board_order(item, index):
    position = item.get("position")
    return (position, index) if isinstance(position, int) else (index, index)


def build_plan(items, running, cap, tick_cap, usage):
    """Build the plan for one tick. Pure: reads inputs and returns a dict."""
    candidates = []
    not_ready = []
    for index, item in enumerate(items):
        if not isinstance(item, dict) or not item.get("repo") or not isinstance(item.get("number"), int):
            raise ValueError(f"board item {index} needs repo and integer number")
        order = board_order(item, index)
        entry, reason = evaluate(item)
        if entry is None:
            not_ready.append((order, {"repo": item["repo"], "number": item["number"], "reason": reason}))
        else:
            candidates.append((order, entry))
    not_ready.sort(key=lambda row: row[0])
    skipped = [row[1] for row in not_ready]

    todo = sorted((row for row in candidates if row[1]["item"]["status"] == "Todo"),
                  key=lambda row: row[0])
    backlog = sorted((row for row in candidates if row[1]["item"]["status"] == "Backlog"),
                     key=lambda row: (row[1]["priority"], row[0]))
    slots_free = max(0, min(cap - running, tick_cap))

    dispatch = []
    quota_provider = None
    for _, entry in todo + backlog:
        if len(dispatch) >= slots_free:
            break
        reason = quota_block({"runner": entry["runner"], "model": entry["model"]}, usage)
        if reason:
            provider = RUNNERS[entry["runner"]]["provider"] or entry["runner"]
            quota_provider = quota_provider or provider
            skipped.append({"repo": entry["item"]["repo"], "number": entry["item"]["number"],
                            "reason": f"quota:{provider}"})
            continue
        dispatch.append({"repo": entry["item"]["repo"], "number": entry["item"]["number"],
                         "runner": entry["runner"], "model": entry["model"], "scope": entry["scope"]})

    if running >= cap:
        idle_reason = None
    elif len(dispatch) >= tick_cap and running + len(dispatch) < cap:
        idle_reason = "cap"
    elif quota_provider is not None:
        idle_reason = f"quota:{quota_provider}"
    else:
        idle_reason = "no-ready"
    first_slot = running + len(dispatch) + 1
    idle = [] if idle_reason is None else [
        {"slot": slot, "reason": idle_reason} for slot in range(first_slot, cap + 1)]

    return {"slots_free": slots_free, "dispatch": dispatch,
            "skipped": skipped, "idle": idle}


def parser():
    command = argparse.ArgumentParser(description=__doc__)
    command.add_argument("--board", required=True, help="recorded board snapshot (JSON list)")
    command.add_argument("--running", required=True, type=int, help="live jobs, fix rounds included")
    command.add_argument("--cap", type=int, default=8, help="concurrent job cap (default 8)")
    command.add_argument("--tick-cap", type=int, default=10, help="new dispatches per tick (default 10)")
    command.add_argument("--quota", required=True, help="provider quota map as inline JSON")
    command.add_argument("--dry-run", action="store_true", help="print the plan; activation is an Owner step")
    return command


def main(argv=None):
    command = parser()
    args = command.parse_args(argv)
    if not args.dry_run:
        print("activation is an Owner step; pass --dry-run to print the plan", file=sys.stderr)
        return 2
    if args.running < 0 or args.cap < 1 or args.tick_cap < 1:
        command.error("--running must be non-negative; --cap and --tick-cap must be positive")
    try:
        items = json.loads(Path(args.board).read_text(encoding="utf-8"))
        usage = json.loads(args.quota)
    except (OSError, ValueError) as exc:
        command.error(str(exc))
    if not isinstance(items, list):
        command.error("--board must contain a JSON list")
    if not isinstance(usage, dict) or not all(isinstance(value, dict) for value in usage.values()):
        command.error("--quota must be a JSON object of provider objects")
    try:
        plan = build_plan(items, args.running, args.cap, args.tick_cap, usage)
    except ValueError as exc:
        command.error(str(exc))
    print(json.dumps(plan, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
