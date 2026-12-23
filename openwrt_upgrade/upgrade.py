"""Deploying router-side helpers, sysupgrade verification, staging, flashing, and reboot."""

from __future__ import annotations

import difflib
import re
import shlex
import tarfile
import time
from pathlib import Path

from .backup import config_backup, write_checksums
from .config import ROUTER_RESTORE_TEMPLATE, UpgradeContext
from .firmware import parse_board_json
from .packages import validate_manifest
from .ssh import RouterSSH
from .ui import UpgradeError, info, log, prompt_yes_no, read_tty, warn

RE_HOST_KEY = re.compile(r"^/etc/dropbear/dropbear_[A-Za-z0-9_]+_host_key$")
RE_STAGED_PATH = re.compile(r"^/tmp/owrt-firmware\.[A-Za-z0-9]+$")
RE_BOOT_ID = re.compile(r"^[a-fA-F0-9-]+$")

# OpenWrt's ubus CLI exits -UBUS_STATUS_CONNECTION_FAILED (-10 -> 246) when procd
# immediately execs /sbin/upgraded without replying and Dropbear relays the exit
# status before the SSH connection drops.
UBUS_CONNECTION_FAILED_EXIT = 246

FORBIDDEN_BACKUP_PREFIXES = ("usr/lib/opkg/", "lib/apk/db/", "overlay/")
FORBIDDEN_BACKUP_FILES = frozenset(
    {"usr/sbin/tailscale", "usr/sbin/tailscaled", "etc/apk/world"}
)

APPEND_SYSUPGRADE_CONF_SH = r"""
set -e
f=/etc/sysupgrade.conf
touch "$f"
if [ -s "$f" ] && [ -n "$(tail -c 1 "$f")" ]; then
    echo >> "$f"
fi
for p in "$@"; do
    grep -Fxq -- "$p" "$f" || printf "%s\n" "$p" >> "$f"
done
"""


def _install_restore_helper(ssh: RouterSSH, local_template: Path) -> None:
    log("Installing package restore helper")
    ssh.write_file_atomic(
        "/root/restore-packages.sh",
        local_template.read_bytes(),
        mode=0o700,
        check_sh_syntax=True,
    )


def deploy_router_files(ssh: RouterSSH, ctx: UpgradeContext) -> None:
    """Validate manifest, confirm settings, and deploy router-side files + sysupgrade.conf."""
    assert ctx.backup_dir is not None
    assert ctx.manifest_path is not None
    backup_dir = ctx.backup_dir

    validate_manifest(ctx.manifest_path)
    if not prompt_yes_no("Accept this manifest and the selected preservation settings?"):
        raise UpgradeError("Stopped before changing router")

    ssh.write_file_atomic("/etc/custom-packages.txt", ctx.manifest_path.read_bytes(), mode=0o600)

    new_helper = backup_dir / "restore-packages.new.sh"
    new_helper.write_bytes(ROUTER_RESTORE_TEMPLATE.read_bytes())

    if not ssh.test_file("/root/restore-packages.sh"):
        _install_restore_helper(ssh, new_helper)
    else:
        router_helper_bytes = ssh.read_file("/root/restore-packages.sh", check=True)
        router_helper = backup_dir / "restore-packages.router.sh"
        router_helper.write_bytes(router_helper_bytes)
        if router_helper_bytes == new_helper.read_bytes():
            log("Router restore helper is up to date")
        else:
            log("Router restore helper differs from this script's version")
            diff = difflib.unified_diff(
                router_helper_bytes.decode("utf-8", errors="replace").splitlines(keepends=True),
                new_helper.read_text(encoding="utf-8").splitlines(keepends=True),
                fromfile=str(router_helper),
                tofile=str(new_helper),
            )
            info("".join(diff).rstrip("\n"))
            if prompt_yes_no("Replace /root/restore-packages.sh with this script's version?"):
                _install_restore_helper(ssh, new_helper)
            else:
                if not ssh.run_ok("test -x /root/restore-packages.sh && /bin/sh -n /root/restore-packages.sh"):
                    raise UpgradeError(
                        "Existing restore helper is not executable or has syntax errors"
                    )
                if not prompt_yes_no("Keep using the existing router-side helper after reboot?"):
                    raise UpgradeError("Existing helper not approved")

    if ctx.tailscale.installed:
        policy = (
            f"{'yes' if ctx.tailscale.enabled else 'no'}\n"
            f"{'yes' if ctx.tailscale.running else 'no'}\n"
        ).encode("utf-8")
        ssh.write_file_atomic("/etc/custom-packages.tailscale-policy", policy, mode=0o600)

    keep: list[str] = ["/etc/custom-packages.txt", "/root/restore-packages.sh"]
    if ctx.tailscale.installed:
        keep.append("/etc/custom-packages.tailscale-policy")
    if ctx.tailscale.state_path:
        keep.append(ctx.tailscale.state_path)
    keep.extend(ctx.custom_sources)

    for key_path in ("/etc/dropbear/authorized_keys", "/root/.ssh/authorized_keys"):
        if ssh.run_ok(
            f"test -f {shlex.quote(key_path)} && ! test -L {shlex.quote(key_path)} "
            f"&& test -s {shlex.quote(key_path)}"
        ):
            keep.append(key_path)

    host_keys_res = ssh.run(
        'for f in /etc/dropbear/dropbear_*_host_key; do '
        'test -f "$f" && ! test -L "$f" && test -s "$f" && printf "%s\\n" "$f"; done; :',
        check=True,
    )
    for line in host_keys_res.text.splitlines():
        if RE_HOST_KEY.fullmatch(line):
            keep.append(line)

    keep_extra_present: list[str] = []
    for extra_path in ctx.config.sysupgrade_keep_extra:
        if ssh.test_exists(extra_path):
            keep_extra_present.append(extra_path)
        else:
            warn(f"Not present on router (listed anyway): {extra_path}")

    ctx.keep_files = keep
    ctx.keep_extra_present = keep_extra_present

    all_entries = [*keep, *ctx.config.sysupgrade_keep_extra]
    ssh.run_sh(APPEND_SYSUPGRADE_CONF_SH, *all_entries, check=True)


def verify_sysupgrade_archive(
    archive_path: Path, keep_files: list[str], keep_extra_present: list[str]
) -> None:
    """Verify the sysupgrade backup tar.gz has required files and no stale package DBs."""
    with tarfile.open(archive_path, "r:gz") as archive:
        members = {re.sub(r"^(?:\./|/)+", "", m.name): m for m in archive.getmembers()}

    for name in members:
        if name.startswith(FORBIDDEN_BACKUP_PREFIXES) or name in FORBIDDEN_BACKUP_FILES:
            raise UpgradeError(
                f"Unsafe stale package/overlay file in sysupgrade backup: {name}; "
                "review /etc/sysupgrade.conf"
            )

    for path in ("/etc/config/network", "/etc/config/system", *keep_files):
        member = members.get(path.lstrip("/"))
        if not member or not member.isfile() or (path != "/etc/custom-packages.txt" and not member.size):
            raise UpgradeError(f"Required preserved file missing/invalid in backup: {path}")

    for path in keep_extra_present:
        stripped = path.strip("/")
        if stripped not in members and not any(n.startswith(stripped + "/") for n in members):
            raise UpgradeError(f"Configured preserved path missing from backup: {path}")


def capture_and_verify_ready_backup(ssh: RouterSSH, ctx: UpgradeContext) -> None:
    """Capture sysupgrade -l and a ready-for-upgrade config archive, then validate it."""
    assert ctx.backup_dir is not None
    keep_list = ssh.run("sysupgrade -l", check=True)
    (ctx.backup_dir / "sysupgrade-keep-list.txt").write_bytes(keep_list.stdout)

    ready_archive = ctx.backup_dir / "config-ready-for-upgrade.tar.gz"
    config_backup(ssh, ready_archive)
    verify_sysupgrade_archive(ready_archive, ctx.keep_files, ctx.keep_extra_present)


def stage_and_test_firmware(ssh: RouterSSH, ctx: UpgradeContext) -> None:
    """Verify free /tmp space, upload firmware, check remote SHA-256, and run `sysupgrade -T`."""
    ctx.phase = "validation"
    assert ctx.firmware is not None
    assert ctx.backup_dir is not None

    log("Checking available /tmp space and transferring verified image")
    fw_size = ctx.firmware.stat().st_size
    free_kb_str = ssh.run(
        "df -Pk /tmp | tail -n 1 | tr -s ' ' | cut -d ' ' -f 4", check=True
    ).text.strip()
    if not free_kb_str.isdigit():
        raise UpgradeError("Could not determine free /tmp space")
    if int(free_kb_str) * 1024 < fw_size + 8 * 1024 * 1024:
        raise UpgradeError("Insufficient /tmp space (need image size plus 8 MiB safety margin)")

    staged = ssh.run("umask 077; mktemp /tmp/owrt-firmware.XXXXXXXX", check=True).text.strip()
    if not RE_STAGED_PATH.fullmatch(staged):
        raise UpgradeError(f"Unexpected staging path: {staged!r}")
    ctx.staged_remote_path = staged

    with ctx.firmware.open("rb") as fh:
        rc = ssh.stream_from_file(f"cat > {shlex.quote(staged)}", fh)
    if rc != 0:
        raise UpgradeError("Firmware transfer failed")

    remote_sha = ssh.run(
        f"sha256sum {shlex.quote(staged)} | cut -d ' ' -f 1", check=True
    ).text.strip().lower()
    if remote_sha != ctx.expected_sha:
        raise UpgradeError(
            f"Router-side firmware checksum mismatch (expected {ctx.expected_sha}, got {remote_sha})"
        )

    test_res = ssh.run(f"sysupgrade -T {shlex.quote(staged)}", capture_stdout=False)
    if test_res.returncode != 0:
        raise UpgradeError(
            "OpenWrt rejected this image. Do not force it; check device migration instructions"
        )

    write_checksums(ctx.backup_dir)
    log("Preflight complete")


def confirm_and_flash(ssh: RouterSSH, ctx: UpgradeContext) -> None:
    """Require explicit UPGRADE confirmation, record boot_id, and invoke `sysupgrade -k`."""
    assert ctx.board is not None
    assert ctx.firmware is not None
    assert ctx.backup_dir is not None

    info(
        f"Router: {ctx.config.host} ({ctx.board.board_name})\n"
        f"Current: {ctx.board.version}\n"
        f"Image: {ctx.firmware}\n"
        f"Backup: {ctx.backup_dir}"
    )
    info("Read device-specific upgrade/recovery notes first. Maintain power and direct LAN access.")

    try:
        confirm = read_tty("Type UPGRADE to flash this image: ")
    except EOFError as exc:
        raise UpgradeError("Not confirmed") from exc
    if confirm != "UPGRADE":
        raise UpgradeError("Upgrade cancelled; no firmware written")

    boot_before = ssh.run("cat /proc/sys/kernel/random/boot_id", check=True).text.strip()
    if not RE_BOOT_ID.fullmatch(boot_before):
        raise UpgradeError("Cannot identify the current boot")
    ctx.boot_id_before = boot_before

    # -k preserves an additional inventory for troubleshooting; custom manifest is authoritative.
    ctx.phase = "flash"
    ctx.flash_started = True
    log("Starting sysupgrade (SSH disconnect is expected; never retry automatically)")
    res = ssh.run(f"sysupgrade -k {shlex.quote(ctx.staged_remote_path)}", capture_stdout=False)
    if res.returncode == UBUS_CONNECTION_FAILED_EXIT:
        info("sysupgrade handed off to stage 2 (ubus connection closed as expected, exit 246)")
    elif res.returncode not in (0, 255):
        raise UpgradeError(f"sysupgrade returned {res.returncode}")


def wait_for_reboot(ssh: RouterSSH, ctx: UpgradeContext) -> None:
    """Poll the router until SSH responds with a different kernel boot_id."""
    ctx.phase = "reboot"
    timeout = ctx.config.reboot_timeout
    log(f"Waiting up to {timeout} seconds for a different boot ID")

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = ssh.run("cat /proc/sys/kernel/random/boot_id", capture_stderr=True)
        boot_after = res.text.strip() if res.returncode == 0 else ""
        if RE_BOOT_ID.fullmatch(boot_after) and boot_after != ctx.boot_id_before:
            return
        time.sleep(5)

    raise UpgradeError("No verified reboot; check LuCI, power, LAN and SSH host key")


def verify_post_boot(ssh: RouterSSH, ctx: UpgradeContext) -> None:
    """Verify booted board/target/release and that preserved files survived reboot."""
    ctx.phase = "restore"
    assert ctx.board is not None
    assert ctx.backup_dir is not None

    after_res = ssh.run("ubus call system board", check=True)
    (ctx.backup_dir / "board-after.json").write_bytes(after_res.stdout)
    after = parse_board_json(after_res.stdout)

    if after.board_name != ctx.board.board_name or after.target != ctx.board.target:
        raise UpgradeError("Booted device/target differs; inspect manually")

    info(f"Booted release: {after.version}")
    if ctx.target_release and after.version != ctx.target_release:
        raise UpgradeError(
            f"Booted release ({after.version}) differs from selected release ({ctx.target_release})"
        )

    for path in ctx.keep_files:
        if not ssh.test_file(path):
            raise UpgradeError(f"Preserved file missing after reboot: {path}")

    if ctx.tailscale.state_path and not ssh.test_nonempty(ctx.tailscale.state_path):
        raise UpgradeError("Tailscale identity state empty after reboot")
