"""Detached package restoration runner, log tailing, and post-restore hook."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from .config import UpgradeContext
from .ssh import RouterSSH
from .ui import UpgradeError, log, prompt_yes_no, warn

START_RESTORE_SH = r"""
if mkdir /tmp/restore-packages.lock 2>/dev/null; then
    :
else
    oldpid=$(cat /tmp/restore-packages.lock/pid 2>/dev/null || :)
    case "$oldpid" in ""|*[!0-9]*) oldpid= ;; esac
    if [ -n "$oldpid" ] && ! kill -0 "$oldpid" 2>/dev/null; then
        rm -rf /tmp/restore-packages.lock
        mkdir /tmp/restore-packages.lock 2>/dev/null || {
            echo "A package restore is already running" >&2
            exit 1
        }
    else
        echo "A package restore is already running (or /tmp/restore-packages.lock is stale)" >&2
        exit 1
    fi
fi
rm -f /tmp/restore-packages.log /tmp/restore-packages.status /tmp/restore-packages.status.tmp
sh -c '
    trap "" HUP
    echo $$ > /tmp/restore-packages.lock/pid
    /root/restore-packages.sh > /tmp/restore-packages.log 2>&1
    rc=$?
    printf "%s\n" "$rc" > /tmp/restore-packages.status.tmp
    mv /tmp/restore-packages.status.tmp /tmp/restore-packages.status
    rm -rf /tmp/restore-packages.lock
' </dev/null >/dev/null 2>&1 &
"""

POLL_STATUS_SH = r"""
if [ -f /tmp/restore-packages.status ]; then
    cat /tmp/restore-packages.status
elif [ -f /tmp/restore-packages.lock/pid ]; then
    pid=$(cat /tmp/restore-packages.lock/pid 2>/dev/null || :)
    case "$pid" in ""|*[!0-9]*) pid= ;; esac
    if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then
        if [ -f /tmp/restore-packages.status ]; then
            cat /tmp/restore-packages.status
        else
            echo DEAD
        fi
    fi
elif [ ! -d /tmp/restore-packages.lock ]; then
    if [ -f /tmp/restore-packages.status ]; then
        cat /tmp/restore-packages.status
    else
        echo DEAD
    fi
fi
"""


def run_detached_restore(ssh: RouterSSH, log_file: Path, *, timeout: int) -> None:
    """Start /root/restore-packages.sh detached on the router and stream its log."""
    log("Starting package restore on the router (detached; router log: /tmp/restore-packages.log)")
    start_res = ssh.run_sh(START_RESTORE_SH)
    if start_res.returncode != 0:
        raise UpgradeError("Could not start the router-side restore helper")

    log_file.write_bytes(b"")
    offset = 0
    status = ""
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        time.sleep(5)
        # Read status/liveness BEFORE reading the log so the final log chunk is complete.
        state_res = ssh.run_sh(POLL_STATUS_SH, capture_stderr=True)
        state = state_res.text.strip() if state_res.returncode == 0 else ""

        chunk_res = ssh.run(
            f"tail -c +{offset + 1} /tmp/restore-packages.log 2>/dev/null; :",
            capture_stderr=True,
        )
        chunk_ok = chunk_res.returncode == 0
        if chunk_ok and chunk_res.stdout:
            with log_file.open("ab") as fh:
                fh.write(chunk_res.stdout)
            sys.stderr.buffer.write(chunk_res.stdout)
            sys.stderr.buffer.flush()
            offset += len(chunk_res.stdout)

        if state.isdigit() and chunk_ok:
            status = state
            break
        if state == "DEAD" and chunk_ok:
            raise UpgradeError(
                "Package restore exited unexpectedly without a status (possibly OOM-killed); "
                f"check {log_file} and /tmp/restore-packages.log, then rerun --restore-only"
            )

    if not status.isdigit():
        raise UpgradeError(
            f"Package restore did not finish within {timeout}s; "
            "check /tmp/restore-packages.log on the router, then rerun --restore-only"
        )
    if status != "0":
        raise UpgradeError(
            f"Package restore incomplete (status {status}). "
            f"Review {log_file}, fix the manifest or repositories, then rerun --restore-only"
        )


def restore_packages_and_check_services(ssh: RouterSSH, ctx: UpgradeContext) -> None:
    """Run router-side package restoration, check Tailscale health, and save post-boot info."""
    assert ctx.backup_dir is not None
    log("Restoring packages from the new release's repositories")
    run_detached_restore(
        ssh,
        ctx.backup_dir / "restore.log",
        timeout=ctx.config.restore_timeout,
    )

    if ctx.tailscale.state_path and ctx.tailscale.running:
        ts_ok = False
        for _ in range(5):
            if ssh.run_ok("command -v tailscale >/dev/null && tailscale status"):
                res = ssh.run("tailscale status")
                if res.stdout:
                    sys.stdout.buffer.write(res.stdout)
                    sys.stdout.buffer.flush()
                ts_ok = True
                break
            time.sleep(3)
        if not ts_ok:
            warn("Tailscale status not healthy yet; inspect LuCI/SSH before relying on it")

    after_sys = ssh.run("df -h; uname -a", check=True)
    (ctx.backup_dir / "system-after.txt").write_bytes(after_sys.stdout)


def run_post_restore_hook(ctx: UpgradeContext) -> None:
    """Optionally execute the user's configured post-restore script."""
    ctx.phase = "post-restore"
    hook = ctx.config.post_restore
    if hook is None:
        return
    if not hook.is_file():
        warn(f"Configured post-restore script not found (skipping): {hook}")
        return
    if not os.access(hook, os.X_OK):
        warn(f"Configured post-restore script is not executable (skipping): {hook}")
        return

    log(f"Executing post-restore script: {hook}")
    if prompt_yes_no("Do you want to execute the post-restore script?"):
        res = subprocess.run([str(hook), ctx.config.host], check=False)
        if res.returncode != 0:
            warn(f"Post-restore script failed (exit {res.returncode})")
