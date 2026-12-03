"""MCP transport for the batch-local dispatch service."""

import builtins
import os
from datetime import datetime
from functools import wraps

from mcp.server import MCPServer

from .capacity import list_batch
from .jobs import Batch
from .routing import Refused


def create_server(batch):
    mcp = MCPServer("kovan")

    def result(function):
        @wraps(function)
        def wrapped(*args, **kwargs) -> dict[str, object]:
            try:
                return {"ok": True, "result": function(*args, **kwargs)}
            except Refused as error:
                return {"ok": False, "error": str(error)}
            except OSError:
                return {"ok": False, "error": "batch file or process operation failed"}
        return wrapped

    @mcp.tool(structured_output=True)
    @result
    def quota() -> dict[str, object]:
        """Read current onWatch quota by provider and window."""
        return batch.quota()

    @mcp.tool(structured_output=True)
    @result
    def route(task_class: str) -> dict[str, object]:
        """Show which executor would be selected without starting work."""
        return batch.route(task_class)

    @mcp.tool(structured_output=True)
    @result
    def status(job: str) -> dict[str, object]:
        """Read the status, events and outcomes for a batch job."""
        return batch.status(job)

    @mcp.tool(structured_output=True)
    @result
    def list() -> dict[str, object]:
        """List batch job states and available dispatch capacity."""
        return list_batch(batch)

    @mcp.tool(structured_output=True)
    @result
    def events(since: int = 0, wait_seconds: int = 0, limit: int = 200) -> dict[str, object]:
        """Read batch events after a cursor, optionally waiting for new lines."""
        return batch.events(since, wait_seconds, limit)

    @mcp.tool(structured_output=True)
    @result
    def wait_runs(runs: builtins.list[dict[str, str]], timeout_seconds: int = 600,
                  stall_seconds: int | None = None) -> dict[str, object]:
        """Wait until a listed run ends, stalls, or the timeout passes."""
        return batch.wait_runs(runs, timeout_seconds, stall_seconds)

    @mcp.tool(structured_output=True)
    @result
    def dispatch(issue: int, task_class: str, scope: str, job_id: str,
                 model: str | None = None, reason: str | None = None) -> dict[str, object]:
        """Start an approved job. A model override requires a reason."""
        return batch.dispatch(issue, task_class, scope, job_id, model, reason)

    @mcp.tool(structured_output=True)
    @result
    def fix(job_id: str, name: str, spec: str,
            model: str | None = None, reason: str | None = None) -> dict[str, object]:
        """Start one small review fix. A model override requires a reason."""
        return batch.fix(job_id, name, spec, model, reason)

    return mcp


def main():
    check_in = os.environ.get("KOVAN_PLAN_STARTED_AT")
    batch = Batch(
        os.environ["KOVAN_BATCH_DIR"],
        os.environ["KOVAN_PROMETHEUS_URL"],
        os.environ["KOVAN_FIX_HELPER"],
        datetime.fromisoformat(check_in) if check_in else None,
    )
    create_server(batch).run(transport="stdio")


if __name__ == "__main__":
    main()
