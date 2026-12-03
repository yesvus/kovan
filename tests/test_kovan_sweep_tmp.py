"""Exercise the dispatch sweep against isolated scratch directories."""

import fcntl
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "tools/kovan/sweep-tmp.sh"


class SweepTmpTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.batch = Path(directory.name)
        self.root = self.batch / "scratch"
        self.root.mkdir()
        self.env = dict(os.environ, KOVAN_SWEEP_ROOT=str(self.root),
                        KOVAN_SWEEP_DAYS="2", KOVAN_BATCH_DIR=str(self.batch))
        self.old = time.time() - 2.5 * 86400

    def age(self, path):
        os.utime(path, (self.old, self.old), follow_symlinks=False)
        return path

    def sweep(self, **overrides):
        result = subprocess.run(
            [SCRIPT], env={**self.env, **overrides}, text=True,
            capture_output=True, timeout=10, check=False,
        )
        self.assertEqual(result.returncode, 0, result)
        return result.stderr

    @staticmethod
    def mountinfo_field(path):
        return (str(path).replace("\\", "\\134").replace(" ", "\\040")
                .replace("\t", "\\011").replace("\n", "\\012"))

    def write_mountinfo(self, mount_points):
        table = self.batch / "mountinfo"
        table.write_text("".join(
            f"{index} 35 98:0 /src {self.mountinfo_field(path)} "
            "rw,noatime master:1 - ext4 /dev/root rw\n"
            for index, path in enumerate(mount_points, start=1)
        ))
        return table

    def test_removes_only_old_unprotected_entries(self):
        stale = self.root / "stale\nentry"
        stale.mkdir()
        (stale / "nested").touch()
        self.age(stale)
        recent = self.root / "recent"
        recent.touch()
        runtime = self.root / "opencode-runtime"
        runtime.mkdir()
        self.age(runtime)
        with socket.socket(socket.AF_UNIX) as server:
            endpoint = self.root / "socket"
            server.bind(str(endpoint))
            self.age(endpoint)
            self.assertIn("removed 1 entries", self.sweep())
            self.assertTrue(endpoint.is_socket())
        self.assertFalse(stale.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(runtime.exists())

    def test_keeps_tezgah_runtime_files(self):
        pid = self.root / "tezgah-sshd.pid"
        pid.write_text("1\n")
        self.age(pid)
        caddyfile = self.root / "tezgah-opencode.Caddyfile"
        caddyfile.write_text(":8080\n")
        self.age(caddyfile)
        state = self.root / "tezgah-state"
        state.mkdir()
        self.age(state)
        other = self.root / "other-old"
        other.touch()
        self.age(other)
        self.assertIn("removed 1 entries", self.sweep())
        self.assertTrue(pid.exists())
        self.assertTrue(caddyfile.exists())
        self.assertTrue(state.is_dir())
        self.assertFalse(other.exists())

    def test_keeps_directory_containing_socket(self):
        socketed = self.root / "socketed"
        nested = socketed / "default"
        nested.mkdir(parents=True)
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(nested / "agent.sock"))
            self.age(socketed)
            control = self.root / "control"
            control.mkdir()
            self.age(control)
            self.assertIn("removed 1 entries", self.sweep())
        self.assertTrue(socketed.is_dir())
        self.assertFalse(control.exists())

    def test_skips_mount_points(self):
        mounted = self.root / "mounted"
        mounted.mkdir()
        plain = self.root / "plain"
        plain.mkdir()
        self.age(mounted)
        self.age(plain)
        stub = self.batch / "stub"
        stub.mkdir()
        mountpoint = stub / "mountpoint"
        mountpoint.write_text(
            "#!/bin/sh\n"
            "for arg do last=$arg; done\n"
            "case $last in */mounted) exit 0 ;; esac\n"
            "exit 1\n"
        )
        mountpoint.chmod(0o755)
        self.sweep(PATH=f"{stub}:{os.environ['PATH']}")
        self.assertTrue(mounted.is_dir())
        self.assertFalse(plain.exists())

    def test_keeps_entry_containing_nested_mount(self):
        stale = self.root / "stale"
        data = stale / "data"
        data.mkdir(parents=True)
        self.age(data)
        self.age(stale)
        plain = self.root / "plain"
        plain.mkdir()
        self.age(plain)
        table = self.write_mountinfo([data])
        self.sweep(KOVAN_SWEEP_MOUNTINFO=str(table))
        self.assertTrue(stale.is_dir())
        self.assertFalse(plain.exists())

    def test_keeps_entry_containing_mount_with_encoded_space(self):
        stale = self.root / "space dir"
        data = stale / "data"
        data.mkdir(parents=True)
        self.age(data)
        self.age(stale)
        table = self.write_mountinfo([data])
        self.assertIn("\\040", table.read_text())
        self.sweep(KOVAN_SWEEP_MOUNTINFO=str(table))
        self.assertTrue(stale.is_dir())

    def test_keeps_candidates_when_mount_inspection_fails(self):
        stale = self.root / "stale"
        stale.touch()
        self.age(stale)
        stderr = self.sweep(
            KOVAN_SWEEP_MOUNTINFO=str(self.batch / "missing-mountinfo"))
        self.assertTrue(stale.exists())
        self.assertIn("mount inspection unavailable", stderr)

    def test_keeps_logical_batch_path_through_symlink(self):
        outside = self.batch / "outside"
        day = outside / "day"
        day.mkdir(parents=True)
        link = self.root / "link"
        link.symlink_to(outside, target_is_directory=True)
        self.age(link)
        self.sweep(KOVAN_BATCH_DIR=str(link / "day"))
        self.assertTrue(link.is_symlink())

    def test_keeps_physical_batch_prefix(self):
        batch = self.root / "ws/jobs/day"
        batch.mkdir(parents=True)
        self.age(self.root / "ws")
        self.sweep(KOVAN_BATCH_DIR=str(batch))
        self.assertTrue((self.root / "ws").is_dir())
        self.assertTrue(batch.is_dir())

    def test_keeps_physical_batch_behind_outside_symlink(self):
        workspace = self.root / "ws"
        batch = workspace / "jobs/day"
        batch.mkdir(parents=True)
        self.age(workspace)
        alias = self.batch / "alias"
        alias.symlink_to(workspace, target_is_directory=True)
        self.sweep(KOVAN_BATCH_DIR=str(alias / "jobs/day"))
        self.assertTrue(workspace.is_dir())

    def test_normalizes_logical_batch_path(self):
        outside = self.batch / "outside"
        day = outside / "day"
        day.mkdir(parents=True)
        link = self.root / "link"
        link.symlink_to(outside, target_is_directory=True)
        self.age(link)
        self.sweep(KOVAN_BATCH_DIR=f"{self.root}/./link/day")
        self.assertTrue(link.is_symlink())

    def test_keeps_candidates_when_process_inspection_fails(self):
        stale = self.root / "stale"
        stale.touch()
        self.age(stale)
        stub = self.batch / "stub"
        stub.mkdir()
        readlink = stub / "readlink"
        readlink.write_text("#!/bin/sh\nexit 1\n")
        readlink.chmod(0o755)
        stderr = self.sweep(PATH=f"{stub}:{os.environ['PATH']}")
        self.assertTrue(stale.exists())
        self.assertIn("process inspection unavailable", stderr)

    def test_keeps_directory_containing_child_fd_and_child_cwd(self):
        held = self.root / "held"
        held.mkdir()
        file = held / "file"
        file.touch()
        self.age(held)
        cwd = self.root / "working"
        cwd.mkdir()
        self.age(cwd)
        control = self.root / "unheld"
        control.touch()
        self.age(control)

        with subprocess.Popen(
            [sys.executable, "-c", 'import sys; f = open(sys.argv[1]); '
             'print("ready", flush=True); sys.stdin.read()', str(file)],
            cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        ) as child:
            try:
                self.assertEqual(child.stdout.readline(), "ready\n")
                self.sweep()
                self.assertTrue(file.exists())
                self.assertTrue(cwd.is_dir())
                self.assertFalse(control.exists())
            finally:
                child.stdin.close()

    def test_keeps_directory_holding_running_executable(self):
        runner = self.root / "runner"
        runner.mkdir()
        path = runner / "sleep"
        shutil.copy("/bin/sleep", path)
        child = subprocess.Popen([str(path), "30"])
        try:
            deadline = time.time() + 5
            while time.time() < deadline:
                try:
                    if os.readlink(f"/proc/{child.pid}/exe") == str(path):
                        break
                except OSError:
                    pass
                time.sleep(0.01)
            else:
                self.fail("child did not start the copied executable")
            self.age(runner)
            control = self.root / "unheld"
            control.touch()
            self.age(control)
            self.sweep()
            self.assertTrue(runner.is_dir())
            self.assertTrue(path.exists())
            self.assertFalse(control.exists())
        finally:
            child.kill()
            child.wait()

    def test_unlinks_symlink_without_touching_target(self):
        outside = self.batch / "outside"
        outside.mkdir()
        target = outside / "file"
        target.touch()
        link = self.root / "link"
        link.symlink_to(outside, target_is_directory=True)
        self.age(link)
        self.sweep()
        self.assertFalse(link.is_symlink())
        self.assertTrue(target.exists())

    def test_rejects_invalid_age(self):
        stale = self.root / "stale"
        stale.touch()
        self.age(stale)
        for value in ("", "0", "-1", "1.5", "two"):
            with self.subTest(value=value):
                self.assertIn("must be a positive integer", self.sweep(KOVAN_SWEEP_DAYS=value))
                self.assertTrue(stale.exists())

    def test_refuses_physical_root_of_slash(self):
        alias = self.batch / "root-link"
        alias.symlink_to("/")
        rm_log = self.batch / "rm.log"
        rm = self.batch / "rm"
        rm.write_text('#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$RM_LOG"\nexit 0\n')
        rm.chmod(0o755)
        path = f"{self.batch}:{os.environ['PATH']}"
        for root in ("/", "//", str(alias)):
            with self.subTest(root=root):
                self.assertIn(
                    "refusing unsafe sweep root",
                    self.sweep(KOVAN_SWEEP_ROOT=root, PATH=path, RM_LOG=str(rm_log)),
                )
                self.assertTrue(not rm_log.exists() or rm_log.stat().st_size == 0)

    def test_skips_when_batch_lock_is_held(self):
        stale = self.root / "stale"
        stale.touch()
        self.age(stale)
        with (self.batch / ".sweep-tmp.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("batch sweep already running", self.sweep())
        self.assertTrue(stale.exists())
