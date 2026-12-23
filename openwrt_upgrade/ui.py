"""Terminal UI, logging, cryptographic hashing, and HTTPS fetching helpers."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path


class UpgradeError(Exception):
    """Fatal error associated with an upgrade phase."""


def log(msg: str) -> None:
    """Print a phase/progress heading to stderr."""
    sys.stderr.write(f"\n==> {msg}\n")
    sys.stderr.flush()


def warn(msg: str) -> None:
    """Print a warning to stderr."""
    sys.stderr.write(f"WARNING: {msg}\n")
    sys.stderr.flush()


def info(msg: str) -> None:
    """Print an informational line to stderr."""
    sys.stderr.write(f"{msg}\n")
    sys.stderr.flush()


def read_tty(prompt_text: str, *, tty_path: str = "/dev/tty") -> str:
    """Read a line directly from /dev/tty so redirection cannot bypass prompts."""
    try:
        # Open separate read and write streams: "r+" uses BufferedRandom, which
        # fails on non-seekable character devices like /dev/tty.
        with (
            open(tty_path, "r", encoding="utf-8", errors="replace") as tty_in,
            open(tty_path, "w", encoding="utf-8", errors="replace") as tty_out,
        ):
            tty_out.write(prompt_text)
            tty_out.flush()
            line = tty_in.readline()
            if not line:
                raise EOFError(f"End of input on {tty_path}")
            return line.rstrip("\r\n")
    except OSError as exc:
        raise UpgradeError(f"Interactive terminal ({tty_path}) required: {exc}") from exc


def prompt_yes_no(question: str) -> bool:
    """Ask a [y/N] confirmation question on /dev/tty."""
    try:
        answer = read_tty(f"{question} [y/N] ")
    except EOFError:
        return False
    return answer in {"y", "Y", "yes", "YES"}


def sha256_file(path: Path) -> str:
    """Return the lowercase hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_https(url: str, dest: Path) -> bool:
    """Download an HTTPS URL to dest using curl (HTTPS-only, including redirects).

    Uses curl rather than urllib so the OS trust store is always used and
    protocol downgrade redirects are rejected natively.
    """
    result = subprocess.run(
        [
            "curl",
            "--fail",
            "--silent",
            "--show-error",
            "--location",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--connect-timeout",
            "10",
            "--max-time",
            "300",
            "--retry",
            "2",
            "--output",
            str(dest),
            url,
        ],
        stdin=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode == 0


def append_lines_cleanly(path: Path, lines: list[str]) -> None:
    """Append lines to a text file, ensuring a preceding trailing newline."""
    if not lines:
        return
    needs_newline = False
    if path.exists() and path.stat().st_size > 0:
        with path.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            needs_newline = fh.read(1) != b"\n"
    with path.open("a", encoding="utf-8") as fh:
        if needs_newline:
            fh.write("\n")
        for line in lines:
            fh.write(f"{line}\n")
