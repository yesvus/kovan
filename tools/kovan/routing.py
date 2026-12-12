"""Roster routing and onWatch quota reads."""

import json
import math
import os
import sys
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen

TABLE = json.loads(Path(__file__).with_name("routing.json").read_text())
MODELS = TABLE["models"]
RUNNERS = TABLE["runners"]
EXTERNAL_RUNNERS = frozenset({"agy", "codex", "opencode"})
QUOTA_RUNNERS = {
    **RUNNERS,
    "opencode": {"provider": "opencode", "windows": ["five_hour", "weekly", "monthly"]},
}

# Providers that use the roster quota gate: block at 95 % weekly and above 85 %
# five-hour. Other providers keep the older 80 % rule.
ROSTER_GATE = {
    "codex": {"five_hour": 85, "weekly": 95},
    "antigravity": {"five_hour": 85, "weekly": 95},
    "opencode": {"five_hour": 85, "weekly": 95, "monthly": 95},
}


class Refused(ValueError):
    """A request cannot be carried out under the dispatch rules."""


UNROUTED_MODEL_PREFIX = "gemini-4-carbon"


def check_model_allowed(model_name):
    """Refuse models explicitly excluded from routing (matching dispatch-job.sh)."""
    if not isinstance(model_name, str):
        return
    normalized = model_name.strip().lower().rsplit("/", 1)[-1]
    if normalized == UNROUTED_MODEL_PREFIX or normalized.startswith(f"{UNROUTED_MODEL_PREFIX}-"):
        raise Refused(f"model is not routed: {UNROUTED_MODEL_PREFIX}")


def prometheus_query(prometheus_url, expression, result_type, **params):
    try:
        url = urlsplit(prometheus_url)
        valid = url.scheme in {"http", "https"} and url.hostname and not any(
            (url.username, url.password, url.query, url.fragment)
        )
    except ValueError:
        valid = False
    if not valid:
        raise Refused("Prometheus URL must be an HTTP(S) base URL without credentials")
    query = urlencode({"query": expression, **params})
    try:
        with urlopen(f"{prometheus_url.rstrip('/')}/api/v1/query?{query}", timeout=5) as response:
            result = json.load(response)
        if result["status"] != "success" or result["data"]["resultType"] != result_type:
            raise ValueError
        return result["data"]["result"]
    except (OSError, HTTPException, ValueError, KeyError, TypeError, IndexError):
        raise Refused("onWatch quota is unavailable from Prometheus") from None


def quota(prometheus_url):
    """Return the highest utilization for each provider and quota window."""
    rows = prometheus_query(prometheus_url, "onwatch_quota_utilization_percent", "vector")
    usage = {}
    try:
        for row in rows:
            labels = row["metric"]
            provider, window = labels["provider"], labels["quota_type"]
            value = float(row["value"][1])
            if not provider or not window or not math.isfinite(value) or value < 0:
                raise ValueError
            windows = usage.setdefault(provider, {})
            windows[window] = max(windows.get(window, value), value)
        if not usage:
            raise ValueError
    except (OSError, HTTPException, ValueError, KeyError, TypeError, IndexError):
        raise Refused("onWatch quota is unavailable from Prometheus") from None
    return usage


def quota_block(model, usage):
    runner = QUOTA_RUNNERS[model["runner"]]
    provider = runner["provider"]
    if provider is None:
        return None
    five_hour, weekly, *monthly_windows = runner["windows"]
    windows = usage.get(provider, {})
    if any(window not in windows for window in runner["windows"]):
        return f"{provider} quota is incomplete"
    limits = ROSTER_GATE.get(provider)
    if limits is None:
        if windows[five_hour] > 80:
            return f"{provider} {five_hour} is above 80%"
        weekly_usage = windows[weekly]
        if weekly_usage > 80:
            return f"{provider} {weekly} has insufficient headroom"
        return None
    if windows[five_hour] > limits["five_hour"]:
        return f"{provider} {five_hour} is above {limits['five_hour']}%"
    for window, limit in zip([weekly, *monthly_windows], ["weekly", "monthly"]):
        ceiling = limits[limit]
        if windows[window] >= ceiling:
            return f"{provider} {window} is at or above {ceiling}%"
    return None


def task_for(task_class):
    task = TABLE["tasks"].get(task_class)
    if task is None or not task["dispatchable"]:
        raise Refused("unknown or non-dispatchable task class")
    return task


def external(model_name):
    """Return whether the model name runs outside the issuing session."""
    return MODELS[model_name]["runner"] in EXTERNAL_RUNNERS and model_name != "mimo"


def external_executors(task):
    """List the task's executors and fallback that run outside the session."""
    candidates = [*task["executors"], *([task["fallback"]] if task["fallback"] else [])]
    return [candidate for candidate in candidates if external(candidate)]


def route(task_class, quota):
    """Select an available executor, without automatically escalating."""
    task = task_for(task_class)
    blocked = []
    for candidate in external_executors(task):
        model = MODELS[candidate]
        reason = quota_block(model, quota)
        if reason is None:
            check_model_allowed(model["model"])
            return {**model, "reason": "; ".join(blocked) if blocked else "roster first choice"}
        blocked.append(reason)
    if not blocked:
        raise Refused(f"{task_class} has no external executor in the routing table")
    raise Refused("no dispatchable executor with verified headroom: " + "; ".join(blocked))


def override(task_class, model_name, reason, usage):
    if not reason or not reason.strip():
        raise Refused("a model override requires a reason")
    check_model_allowed(model_name)
    model = next((entry for entry in MODELS.values() if entry["model"] == model_name), None)
    if model is None or model["runner"] not in EXTERNAL_RUNNERS:
        raise Refused("override must name an external model in the routing table")
    if model_name == MODELS["mimo"]["model"]:
        raise Refused("the Mimo trial requires a verified one-file spec")
    if not external_executors(task_for(task_class)):
        raise Refused(f"{task_class} has no external executor in the routing table")
    if blocked := quota_block(model, usage):
        raise Refused(blocked)
    return {**model, "reason": reason.strip()}


def main(argv=None, env=None):
    """CLI entry point: resolve a task class to `runner model reason`."""
    args = list(sys.argv[1:] if argv is None else argv)
    environ = os.environ if env is None else env
    if len(args) != 1 or not args[0].strip():
        print("usage: routing.py <task-class>", file=sys.stderr)
        return 2
    prometheus_url = environ.get("KOVAN_PROMETHEUS_URL", "").strip()
    if not prometheus_url:
        print("KOVAN_PROMETHEUS_URL is not set", file=sys.stderr)
        return 1
    task_class = args[0]
    try:
        task_for(task_class)
        choice = route(task_class, quota(prometheus_url))
    except Refused as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"{choice['runner']} {choice['model']} {choice['reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
