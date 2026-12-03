#!/usr/bin/env python3
"""Expose the dispatcher's executor operations over a local Unix socket."""
import base64
from datetime import datetime, timedelta, timezone
import fcntl
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
SOCKET = "/run/kovan-gh/broker.sock"
BRANCH = re.compile(r"day/[1-9][0-9]*-[0-9]{8}(?:-[a-zA-Z0-9_-]+)?")
AREA = re.compile(r"area:[a-z0-9][a-z0-9-]*")
RISK_FLOOR_LABELS = frozenset({"risk:low", "risk:medium", "risk:high"})
SHA = re.compile(r"[0-9a-f]{40}")
MAX_BODY = 1024 * 1024
PUSH_BUDGET = 180
# An explicit PATH is required: the default POSIX search path starts with an
# empty element, so a worker worktree could supply the broker's git.
SAFE_PATH = "/usr/bin:/bin"


class Refused(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def http(method, url, headers, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Content-Type": "application/json", **headers,
    })
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(req, timeout=15) as response:
            return response.status, json.loads(response.read()) if response.status != 204 else None, response.headers
    except urllib.error.HTTPError as error:
        error.close()
        return error.code, None, {}


class Token:
    def __init__(self, call=http):
        self.call = call
        self.lock = threading.Lock()
        self.cached = None
        self.expires = datetime.min.replace(tzinfo=timezone.utc)

    def get(self):
        with self.lock:
            if datetime.now(timezone.utc) + timedelta(minutes=10) < self.expires:
                return self.cached
            try:
                base = urllib.parse.urlsplit(os.environ["KOVAN_OPENBAO_ADDR"])
                if (base.scheme != "https" or not base.hostname or base.username is not None
                        or base.path not in ("", "/") or base.query or base.fragment):
                    raise ValueError
                url = f"{base.scheme}://{base.netloc}/v1"
                jwt = Path(os.environ.get("KOVAN_BROKER_SA_TOKEN_FILE",
                                          "/var/run/secrets/openbao/token")).read_text().strip()
                status, login, _ = self.call("POST", url + "/auth/kubernetes/login", {},
                                             {"role": "github-agent-executor", "jwt": jwt})
                if status != 200:
                    raise ValueError
                status, body, _ = self.call("GET", url + "/github-executor/token/executor",
                                            {"X-Vault-Token": login["auth"]["client_token"]})
                if status != 200:
                    raise ValueError
                token = body["data"]["token"]
                expires = datetime.fromisoformat(body["data"]["expires_at"].replace("Z", "+00:00"))
                if not re.fullmatch(r"[A-Za-z0-9_-]+", token) or expires <= datetime.now(timezone.utc):
                    raise ValueError
                self.cached, self.expires = token, expires
                return token
            except (OSError, KeyError, TypeError, ValueError, AttributeError):
                raise Refused(503, "broker not activated") from None


def git(args, cwd, env, timeout=60):
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL, timeout=timeout).stdout


def push(repo, branch, head, worktree, base, token):
    deadline = time.monotonic() + PUSH_BUDGET

    def timed(args, cwd, env):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Refused(504, "git push timed out")
        return git(args, cwd, env, timeout=max(1, remaining))

    # Worktree configuration is never used by an authenticated Git process.
    env = {"PATH": SAFE_PATH, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
    ref = "refs/heads/" + branch
    base_ref = "refs/heads/" + base
    url = f"https://github.com/{repo}.git"
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    network_env = {**env, "GIT_CONFIG_COUNT": "5",
                   "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
                   "GIT_CONFIG_KEY_1": "http.extraheader",
                   "GIT_CONFIG_VALUE_1": f"Authorization: Basic {auth}",
                   "GIT_CONFIG_KEY_2": "http.followRedirects", "GIT_CONFIG_VALUE_2": "false",
                   "GIT_CONFIG_KEY_3": "core.hooksPath", "GIT_CONFIG_VALUE_3": "/dev/null",
                   "GIT_CONFIG_KEY_4": "protocol.https.allow", "GIT_CONFIG_VALUE_4": "always",
                   "GIT_ALLOW_PROTOCOL": "https"}
    try:
        with tempfile.TemporaryDirectory() as scratch:
            source = Path(worktree).resolve(strict=True)
            objects = timed(["rev-parse", "--path-format=absolute", "--git-path", "objects"], source, env)
            if timed(["rev-parse", "--verify", ref], source, env).strip().decode() != head:
                raise Refused(400, "worktree head mismatch")
            timed(["init", "-q", "--bare", "--template="], scratch, env)
            timed(["fetch", "-q", "--no-tags", url, base_ref + ":refs/broker/base"], scratch, network_env)
            object_dir = os.fsdecode(objects.removesuffix(b"\n"))
            if not os.path.isabs(object_dir) or any(c in object_dir for c in (":", "\n", '"')):
                raise Refused(400, "invalid worktree object directory")
            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = object_dir
            common = timed(["merge-base", "refs/broker/base", head], scratch, env).strip().decode()
            changes = [
                ["diff", "--no-renames", "--name-only", common + ".." + head],
                ["log", "--full-history", "--no-renames", "--format=", "--name-only", "-m", common + ".." + head],
            ]
            if any(timed([*args, "--", ".github/workflows"], scratch, env).strip() for args in changes):
                raise Refused(403, "workflow change needs Owner push")
            timed(["update-ref", ref, head], scratch, env)
            timed(["push", "-q", "--no-verify", "--recurse-submodules=no", url, ref],
                  scratch, {**network_env, "GIT_ALTERNATE_OBJECT_DIRECTORIES": object_dir})
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Refused(502, "git push failed") from None


# Each action fixes its method, endpoint and accepted parameters.
ACTIONS = {
    "issue-get": ("GET", "/issues/{number}", ("number",)),
    "issue-comments": ("GET", "/issues/{number}/comments", ("number",)),
    "pulls-open": ("GET", "/pulls", ()),
    "issue-comment": ("POST", "/issues/{number}/comments", ("number", "body")),
    "pr-comment": ("POST", "/issues/{number}/comments", ("number", "body")),
    "label-add": ("POST", "/issues/{number}/labels", ("number", "labels")),
    "label-remove": ("DELETE", "/issues/{number}/labels/{label}", ("number", "label")),
    "pr-labels-add": ("POST", "/issues/{number}/labels", ("number", "labels")),
    "issue-status": ("PATCH", "/issues/{number}", ("number", "status")),
    "pr-create": ("POST", "/pulls", ("head", "base", "title", "body")),
    "push": (None, None, ("branch", "worktree", "commit")),
}


def scalar(value, kind, nullable=False):
    if type(value) is kind or (nullable and value is None):
        return value
    raise Refused(502, "invalid GitHub response")


def issue_status(data):
    return scalar((data.get("status") or {}).get("name"), str, nullable=True)


def filtered(action, data):
    if action == "issue-get":
        return {"number": scalar(data["number"], int), "title": scalar(data["title"], str),
                "body": scalar(data["body"], str, nullable=True), "state": scalar(data["state"], str),
                "status": issue_status(data),
                "labels": [scalar(item["name"], str) for item in scalar(data["labels"], list)]}
    if action == "issue-comments":
        return [{"login": scalar((row.get("user") or {}).get("login"), str, nullable=True) or "",
                 "created_at": scalar(row["created_at"], str),
                 "body": scalar(row["body"], str)} for row in data]
    if action == "pulls-open":
        return [{"number": scalar(row["number"], int), "title": scalar(row["title"], str),
                 "draft": scalar(row["draft"], bool), "ref": scalar(row["head"]["ref"], str),
                 "sha": scalar(row["head"]["sha"], str),
                 "repo": scalar((row["head"]["repo"] or {}).get("full_name"), str, nullable=True)} for row in data]
    if action == "pr-create":
        return {"html_url": scalar(data["html_url"], str)}
    return {}


class Broker:
    def __init__(self, token, call=http, push_branch=push):
        self.token, self.call, self.push_branch = token, call, push_branch
        self.created_prs = set()

    def handle(self, request):
        action, repo = request.pop("action"), request.pop("repo")
        method, path, fields = ACTIONS[action]
        if (not isinstance(repo, str)
                or not re.fullmatch(r"yesvus/[A-Za-z0-9_.-]{1,100}", repo)
                or repo.split("/")[1] in (".", "..")
                or not allowed_repo(repo)):
            raise Refused(400, "repository is not allow-listed")
        if request.keys() != set(fields) or any(
                not isinstance(value, list if key == "labels" else str) for key, value in request.items()):
            raise Refused(400, "invalid broker parameters")
        if "number" in fields and not re.fullmatch(r"[1-9][0-9]*", request["number"]):
            raise Refused(400, "invalid issue or PR number")
        labels = request.get("labels", [request["label"]] if "label" in fields else ["in-progress"])
        if not labels or any(
            not isinstance(label, str) or (
                label != "in-progress"
                and not AREA.fullmatch(label)
                and not (action == "pr-labels-add" and label in RISK_FLOOR_LABELS)
            )
            for label in labels
        ):
            raise Refused(400, "label is not allow-listed")
        if action == "pr-labels-add" and RISK_FLOOR_LABELS.intersection(labels):
            if (repo, request["number"]) not in self.created_prs:
                raise Refused(403, "risk labels require a PR created by this broker")
        if "status" in fields and not 0 < len(request["status"]) <= 100:
            raise Refused(400, "status is not allow-listed")
        branch = request.get("branch", request.get("head"))
        if branch is not None and not BRANCH.fullmatch(branch):
            raise Refused(400, "invalid job branch")
        if action == "push" and not SHA.fullmatch(request["commit"]):
            raise Refused(400, "invalid commit")

        token = self.token.get()
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                   "User-Agent": "kovan-github-broker", "X-GitHub-Api-Version": "2022-11-28"}
        endpoint = f"{API}/repos/{repo}"
        if action in ("pr-create", "push"):
            status, data, _ = self.call("GET", endpoint, headers)
            self.check_status(status)
            base = data["default_branch"]
            if (not isinstance(base, str) or not base or branch == base
                    or (action == "pr-create" and request["base"] != base)):
                raise Refused(400, "invalid default branch")
            if action == "push":
                self.push_branch(repo, branch, request["commit"], request["worktree"], base, token)
                return "{}"

        url = endpoint + (path.format(number=request.get("number"),
                                      label=urllib.parse.quote(request.get("label", ""), safe="")))
        body = {key: value for key, value in request.items() if key not in ("number", "label")}
        if action in ("issue-comments", "pulls-open"):
            rows = []
            query = "state=open&" if action == "pulls-open" else ""
            for page in range(1, 101):
                status, data, response_headers = self.call("GET", f"{url}?{query}per_page=100&page={page}", headers)
                self.check_status(status)
                rows.extend(filtered(action, data))
                if not re.search(r'rel="next"', response_headers.get("Link", "")):
                    return json.dumps(rows).replace(token, "[redacted]")
            raise Refused(502, "GitHub pagination exhausted")
        status, data, _ = self.call(method, url, headers, body or None)
        self.check_status(status)
        # Issue REST endpoints can ignore unrecognized fields on a successful PATCH.
        if action == "issue-status" and issue_status(data) != request["status"]:
            raise Refused(404, "issue status unavailable")
        result = filtered(action, data)
        if action == "pr-create":
            self.created_prs.add((repo, str(scalar(data["number"], int))))
        return json.dumps(result).replace(token, "[redacted]")

    @staticmethod
    def check_status(status):
        if not 200 <= status < 300:
            raise Refused(status if 400 <= status < 500 else 502, "GitHub request failed")


def allowed_repo(repo):
    script = Path(__file__).with_name("repository.sh").resolve()
    return subprocess.run(
        ["bash", "-c", 'source "$1" && kovan_select_repo "$2"', "broker", str(script), repo],
        env={"PATH": SAFE_PATH}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=5,
    ).returncode == 0


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(60)
        super().setup()

    def log_message(self, *_args):
        pass

    def do_POST(self):
        try:
            length = int(self.headers["Content-Length"] or 0)
            if self.path != "/action" or not 0 < length <= MAX_BODY:
                raise Refused(400, "invalid broker request")
            request = json.loads(self.rfile.read(length))
            if (not isinstance(request, dict)
                    or not isinstance(request.get("action"), str)
                    or request["action"] not in ACTIONS or "repo" not in request):
                raise Refused(400, "unknown broker action")
            body = self.server.broker.handle(request)
            status = 200
        except Refused as exc:
            status, body = exc.status, json.dumps({"error": str(exc)})
        except (ValueError, TypeError):
            status, body = 400, '{"error":"invalid broker request"}'
        except (KeyError, OSError, subprocess.SubprocessError, AttributeError):
            status, body = 502, '{"error":"broker request failed"}'
        payload = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    lock_fd = None

    def handle_error(self, *_args):
        # Never print request data or an upstream exception.
        pass

    def server_close(self):
        super().server_close()
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None


def _clear_stale_socket(path):
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(st.st_mode):
        raise SystemExit("refusing to replace non-socket path")
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(1)
        try:
            probe.connect(path)
        except (ConnectionRefusedError, FileNotFoundError):
            os.unlink(path)
            return
        except TimeoutError:
            raise SystemExit("broker socket busy; refusing to replace it")
        except OSError:
            raise SystemExit("cannot probe broker socket")
        raise SystemExit("broker already running")
    finally:
        probe.close()


def create_server(path, broker):
    # Serialize recovery and bind so a concurrent starter cannot unlink the
    # socket another starter just bound.
    try:
        fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    except (FileNotFoundError, NotADirectoryError):
        raise SystemExit("broker socket directory unavailable") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("broker already starting") from None
        _clear_stale_socket(path)
        old_mask = os.umask(0o117)
        try:
            server = Server(path, Handler)
        finally:
            os.umask(old_mask)
    except BaseException:
        os.close(fd)
        raise
    server.broker = broker
    server.lock_fd = fd
    return server


def main():
    path = os.environ.get("KOVAN_BROKER_SOCKET", SOCKET)
    with create_server(path, Broker(Token())) as server:
        try:
            server.serve_forever()
        finally:
            os.unlink(path)


if __name__ == "__main__":
    main()
