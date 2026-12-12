"""Check GitHub token routing through the board's shell entry points."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


BOARD = Path(__file__).resolve().parents[1] / "tools/kovan/board.sh"


class BoardTokenTests(unittest.TestCase):
    def test_project_status_uses_separate_token_when_present(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gh = root / "gh"
            gh.write_text(r"""#!/usr/bin/env bash
set -eu
printf '%s %s\n' "$2" "$GH_TOKEN" >> "$d/calls"
case "$2 $*" in
  'graphql '*updateProjectV2ItemFieldValue*)
    printf '%s\n' '{"data":{"updateProjectV2ItemFieldValue":{"projectV2Item":{"id":"item"}}}}'
    ;;
  '-X api -X PATCH repos/yesvus/birted/issues/17 -f status=In progress') ;;
  *) exit 1 ;;
esac
""")
            gh.chmod(0o755)
            for project_token in (None, "", "projtok"):
                with self.subTest(project_token=project_token):
                    calls = root / "calls"
                    calls.unlink(missing_ok=True)
                    env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", GH_TOKEN="original")
                    env.pop("KOVAN_PROJECT_TOKEN", None)
                    env.pop("KOVAN_GITHUB_BROKER", None)
                    if project_token is not None:
                        env["KOVAN_PROJECT_TOKEN"] = project_token
                    result = subprocess.run(
                        ["bash", "-eu", "-c", """
source "$1"
export d="$2"
board_item=item board_project=project board_field=field board_options='In progress=option'
native_status_writable=1 issue_api=repos/yesvus/birted/issues/17
set_issue_status 'In progress'
""", "bash", str(BOARD), directory],
                        env=env, text=True, capture_output=True, timeout=5,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(calls.read_text().splitlines(), [
                        f"graphql {project_token or 'original'}",
                        "-X original",
                    ])

    def test_broker_board_lookup_succeeds_under_set_u(self):
        # A successful lookup leaves board_lookup_failed unset; the claim guard
        # must default it instead of aborting on an unbound variable.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gh = root / "gh"
            gh.write_text(r"""#!/usr/bin/env bash
set -eu
[[ "$2" == graphql ]] || exit 1
printf '%s\n' 'OPEN|item|project|field|Todo|In progress=option'
""")
            gh.chmod(0o755)
            env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", GH_TOKEN="original")
            env.update(KOVAN_PROJECT_TOKEN="projtok", KOVAN_GITHUB_BROKER="1",
                       KOVAN_PROJECT_GRAPHQL="1")
            result = subprocess.run(
                ["bash", "-eu", "-c", """
source "$1"
export d="$2"
repository=yesvus/ops issue=2045 claim_log="$d/claim.log"
load_board_row_for_claim
printf '%s/%s\\n' "$board_item" "$status"
""", "bash", str(BOARD), directory],
                env=env, text=True, capture_output=True, timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "item/Todo\n")
