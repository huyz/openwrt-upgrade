"""SSH transport wrapper for executing commands safely on an OpenWrt router."""

from __future__ import annotations

import os
import posixpath
import shlex
import subprocess
from dataclasses import dataclass

from .ui import UpgradeError

SSH_OPTS: tuple[str, ...] = (
    "-T",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=5",
    "-o",
    "ConnectionAttempts=1",
    "-o",
    "ServerAliveInterval=5",
    "-o",
    "ServerAliveCountMax=3",
    "-o",
    "ControlMaster=no",
    "-o",
    "ControlPath=none",
    "-o",
    "StrictHostKeyChecking=yes",
)


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: bytes
    stderr: bytes

    @property
    def text(self) -> str:
        return self.stdout.decode("utf-8", errors="replace")


class RouterSSH:
    """Non-interactive SSH client for an OpenWrt router (BusyBox/ash)."""

    def __init__(self, host: str) -> None:
        self.host = host
        self._env = {**os.environ, "LC_ALL": "C"}

    def _base_cmd(self, remote_cmd: str) -> list[str]:
        return ["ssh", *SSH_OPTS, "--", self.host, remote_cmd]

    def run(
        self,
        remote_cmd: str,
        *,
        input_data: bytes | None = None,
        check: bool = False,
        capture_stdout: bool = True,
        capture_stderr: bool = False,
    ) -> CommandResult:
        """Execute a remote shell command and optionally capture stdout/stderr."""
        proc = subprocess.run(
            self._base_cmd(remote_cmd),
            input=input_data if input_data is not None else b"",
            stdout=subprocess.PIPE if capture_stdout else None,
            stderr=subprocess.PIPE if capture_stderr else None,
            env=self._env,
            check=False,
        )
        res = CommandResult(
            returncode=proc.returncode,
            stdout=proc.stdout or b"",
            stderr=proc.stderr or b"",
        )
        if check and res.returncode != 0:
            detail = res.stderr.decode("utf-8", errors="replace").strip()
            msg = f"Remote SSH command failed (exit {res.returncode})"
            if detail:
                msg = f"{msg}: {detail}"
            raise UpgradeError(msg)
        return res

    def run_ok(self, remote_cmd: str) -> bool:
        """Return True if the remote command exits 0 (stderr suppressed)."""
        return self.run(remote_cmd, capture_stderr=True).returncode == 0

    def run_sh(
        self,
        script: str,
        *args: str,
        check: bool = False,
        capture_stderr: bool = False,
    ) -> CommandResult:
        """Run a multi-line BusyBox sh script via stdin with safely quoted args."""
        if args:
            quoted = " ".join(shlex.quote(a) for a in args)
            cmd = f"sh -s -- {quoted}"
        else:
            cmd = "sh -s"
        return self.run(
            cmd,
            input_data=script.encode("utf-8"),
            check=check,
            capture_stderr=capture_stderr,
        )

    def stream_to_file(
        self,
        remote_cmd: str,
        dest_file,
        *,
        capture_stderr: bool = False,
    ) -> int:
        """Stream stdout of a remote command directly into an open binary file."""
        proc = subprocess.run(
            self._base_cmd(remote_cmd),
            stdin=subprocess.DEVNULL,
            stdout=dest_file,
            stderr=subprocess.PIPE if capture_stderr else None,
            env=self._env,
            check=False,
        )
        return proc.returncode

    def stream_from_file(self, remote_cmd: str, src_file) -> int:
        """Stream an open binary file into stdin of a remote command."""
        proc = subprocess.run(
            self._base_cmd(remote_cmd),
            stdin=src_file,
            stdout=subprocess.DEVNULL,
            env=self._env,
            check=False,
        )
        return proc.returncode

    def read_file(self, path: str, *, check: bool = True) -> bytes:
        """Read a file from the router."""
        res = self.run(f"cat {shlex.quote(path)}", check=check, capture_stderr=not check)
        return res.stdout

    def write_file_atomic(
        self,
        dest: str,
        data: bytes,
        *,
        mode: int = 0o600,
        check_sh_syntax: bool = False,
    ) -> None:
        """Atomically write data to dest on the router using mktemp + mv."""
        parent = posixpath.dirname(dest)
        base = posixpath.basename(dest)
        q_dest = shlex.quote(dest)
        q_template = shlex.quote(f"{parent}/{base}.XXXXXX")
        syntax_cmd = '/bin/sh -n "$t"; ' if check_sh_syntax else ""
        cmd = (
            f"set -e; umask 077; t=$(mktemp {q_template}); "
            f'trap \'rm -f "$t"\' EXIT; cat > "$t"; '
            f'chmod {mode:o} "$t"; {syntax_cmd}mv "$t" {q_dest}'
        )
        self.run(cmd, input_data=data, check=True)

    def test_file(self, path: str) -> bool:
        return self.run_ok(f"test -f {shlex.quote(path)}")

    def test_exists(self, path: str) -> bool:
        return self.run_ok(f"test -e {shlex.quote(path)}")

    def test_nonempty(self, path: str) -> bool:
        return self.run_ok(f"test -s {shlex.quote(path)}")

    def test_exec(self, path: str) -> bool:
        return self.run_ok(f"test -x {shlex.quote(path)}")
