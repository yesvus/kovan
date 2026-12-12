"""MCP transport for the batch-local dispatch service."""

import argparse
import builtins
import os
from functools import wraps

from mcp.server import MCPServer

from .capacity import list_batch
from .jobs import Batch
from .routing import Refused

DEFAULT_TRANSPORT = "stdio"
# Bind loopback by default. Any other bind must be opted into explicitly through
# KOVAN_MCP_HOST or --host so an accidental start never exposes the dispatch
# tools on every interface.
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8790
SUPPORTED_TRANSPORTS = frozenset({"stdio", "streamable-http"})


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


def parse_transport(raw):
    transport = (raw or "").strip()
    if transport not in SUPPORTED_TRANSPORTS:
        allowed = ", ".join(sorted(SUPPORTED_TRANSPORTS))
        raise Refused(f"unsupported transport {raw!r}; expected one of: {allowed}")
    return transport


def parse_port(raw):
    message = f"invalid port {raw!r}; expected an integer from 1 to 65535"
    if isinstance(raw, bool):
        raise Refused(message)
    if isinstance(raw, int):
        port = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text.isascii() or not text.isdigit():
            raise Refused(message)
        port = int(text)
    else:
        raise Refused(message)
    if not 1 <= port <= 65535:
        raise Refused(message)
    return port


def parse_host(raw):
    host = (raw or "").strip()
    if not host or any(ch.isspace() for ch in host):
        raise Refused(f"invalid host {raw!r}")
    return host


def parse_args(argv=None, env=None):
    environ = os.environ if env is None else env
    parser = argparse.ArgumentParser(description="Run the Kovan MCP server.")
    parser.add_argument(
        "--transport",
        default=environ.get("KOVAN_MCP_TRANSPORT", DEFAULT_TRANSPORT),
        help=f"MCP transport: stdio or streamable-http (default: {DEFAULT_TRANSPORT})",
    )
    parser.add_argument(
        "--host",
        default=environ.get("KOVAN_MCP_HOST", DEFAULT_HOST),
        help=f"HTTP bind host when using streamable-http (default: {DEFAULT_HOST})",
    )
    parser.add_argument(
        "--port",
        default=environ.get("KOVAN_MCP_PORT", str(DEFAULT_PORT)),
        help=f"HTTP bind port when using streamable-http (default: {DEFAULT_PORT})",
    )
    args = parser.parse_args(argv)
    return (
        parse_transport(args.transport),
        parse_host(args.host),
        parse_port(args.port),
    )


def run_server(batch, *, transport=DEFAULT_TRANSPORT, host=DEFAULT_HOST, port=DEFAULT_PORT):
    transport = parse_transport(transport)
    server = create_server(batch)
    if transport == "stdio":
        return server.run(transport="stdio")
    host = parse_host(host)
    port = parse_port(port)
    return server.run(transport="streamable-http", host=host, port=port)


def main(argv=None, env=None):
    environ = os.environ if env is None else env
    transport, host, port = parse_args(argv, environ)
    batch = Batch(
        environ["KOVAN_BATCH_DIR"],
        environ["KOVAN_PROMETHEUS_URL"],
        environ["KOVAN_FIX_HELPER"],
    )
    run_server(batch, transport=transport, host=host, port=port)


if __name__ == "__main__":
    main()
