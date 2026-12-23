"""Off-router configuration, system state, and raw MTD flash backups."""

from __future__ import annotations

import os
import re
import secrets
import shlex
import tarfile
from datetime import datetime
from pathlib import Path

from .config import UpgradeContext
from .ssh import RouterSSH
from .ui import UpgradeError, log, prompt_yes_no, sha256_file, warn

RE_MTD_LINE = re.compile(
    r'^(mtd[0-9]+):[ \t]+([a-fA-F0-9]+)[ \t]+([a-fA-F0-9]+)[ \t]+"(.*)"$'
)


def init_backup_dir(ctx: UpgradeContext) -> Path:
    """Create a fresh private (0700) recovery directory and record initial metadata."""
    assert ctx.board is not None
    assert ctx.firmware is not None

    ctx.config.backup_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    board_slug = ctx.board.board_name.replace(",", "_")
    suffix = secrets.token_hex(4)

    backup_dir = ctx.config.backup_root / f"{stamp}-{board_slug}.{suffix}"
    backup_dir.mkdir(mode=0o700, exist_ok=False)
    os.chmod(backup_dir, 0o700)

    (backup_dir / "board-before.json").write_bytes(ctx.board.raw_json)
    (backup_dir / "firmware.sha256").write_text(
        f"{ctx.expected_sha}  {ctx.firmware_name}\n", encoding="utf-8"
    )
    (backup_dir / "firmware-path.txt").write_text(f"{ctx.firmware}\n", encoding="utf-8")
    (backup_dir / "recovery-notes.txt").write_text(
        f"Original firmware: {ctx.board.version}\n"
        f"Board / target: {ctx.board.board_name} / {ctx.board.target}\n"
        "Firmware selector: https://firmware-selector.openwrt.org/\n"
        "Device documentation: https://openwrt.org/toh/start\n"
        "Raw MTD dumps (if present) are read-only ECC-corrected data, not validated\n"
        "NAND/OOB images or an atomic live snapshot. Never write them back blindly.\n"
        "Obtain device-specific rescue/installer images and instructions before flashing.\n"
        "Do not restore stale package databases or an entire old overlay onto new firmware.\n"
        "Keep these files private; they contain secrets.\n",
        encoding="utf-8",
    )

    ctx.backup_dir = backup_dir
    log(f"Recovery directory: {backup_dir}")
    return backup_dir


def config_backup(ssh: RouterSSH, dest: Path) -> None:
    """Stream `sysupgrade -b` off the router and verify the resulting tar.gz archive."""
    part = dest.with_name(f"{dest.name}.part")
    cmd = (
        'set -e; umask 077; f=$(mktemp /tmp/owrt-config.XXXXXX); '
        'trap \'rm -f "$f"\' EXIT; sysupgrade -b "$f" >&2; cat "$f"'
    )
    with part.open("wb") as fh:
        rc = ssh.stream_to_file(cmd, fh)
    if rc != 0:
        raise UpgradeError("Configuration backup failed")

    try:
        with tarfile.open(part, "r:gz") as archive:
            names = [member.name for member in archive.getmembers()]
    except (OSError, tarfile.TarError) as exc:
        raise UpgradeError(f"Invalid configuration archive: {exc}") from exc

    contents_file = dest.with_name(f"{dest.name}.contents")
    contents_file.write_text("".join(f"{name}\n" for name in names), encoding="utf-8")
    part.rename(dest)


def backup_router_state(ssh: RouterSSH, ctx: UpgradeContext) -> None:
    """Capture pre-bootstrap configuration backup and system/MTD/UBI/repo inventories."""
    ctx.phase = "backup"
    assert ctx.backup_dir is not None
    backup_dir = ctx.backup_dir

    config_backup(ssh, backup_dir / "config-before-bootstrap.tar.gz")

    res = ssh.run(
        "cat /etc/openwrt_release; uname -a; df -h; mount; cat /proc/partitions",
        check=True,
    )
    (backup_dir / "system-before.txt").write_bytes(res.stdout)

    mtd_res = ssh.run("if test -r /proc/mtd; then cat /proc/mtd; fi", check=True)
    (backup_dir / "proc-mtd.txt").write_bytes(mtd_res.stdout)

    ubi_res = ssh.run("if command -v ubinfo >/dev/null; then ubinfo -a; fi")
    (backup_dir / "ubi-info.txt").write_bytes(ubi_res.stdout)
    if ubi_res.returncode != 0:
        warn("UBI inventory unavailable")

    repo_res = ssh.run(
        "for f in /etc/apk/repositories /etc/apk/repositories.d/* /etc/opkg/*.conf; do "
        'if test -f "$f"; then printf "\\n--- %s ---\\n" "$f"; cat "$f"; fi; done',
        check=True,
    )
    (backup_dir / "repositories-before.txt").write_bytes(repo_res.stdout)


def _dump_single_mtd(
    ssh: RouterSSH,
    *,
    mtd_dir: Path,
    dev: str,
    expected: int,
    erasesize: int,
    label: str,
    has_nanddump: bool,
) -> None:
    """Stream one MTD partition off the router using nanddump (for NAND) or dd."""
    safe_label = re.sub(r"[^A-Za-z0-9_.-]", "_", label)
    dest = mtd_dir / f"{dev}-{safe_label}.bin"
    part = dest.with_name(f"{dest.name}.part")

    mtype_res = ssh.run(f"cat {shlex.quote(f'/sys/class/mtd/{dev}/type')} 2>/dev/null || :")
    mtype = mtype_res.text.strip()
    extra = f", {mtype}" if mtype else ""
    log(f"Reading {dev} ({safe_label}, {expected} bytes{extra})")

    is_nand = mtype in {"nand", "mlc-nand"}
    if has_nanddump and is_nand:
        cmd = (
            f"set -e; p=/dev/{dev}ro; test -c \"$p\" || p=/dev/{dev}; "
            'test -c "$p"; nanddump --bb=skipbad -q "$p"'
        )
        with part.open("wb") as fh:
            rc = ssh.stream_to_file(cmd, fh)
        if rc == 0:
            actual = part.stat().st_size
            valid_short = (
                0 < actual < expected
                and erasesize > 0
                and (expected - actual) % erasesize == 0
            )
            if actual == expected or valid_short:
                if actual < expected:
                    skipped = (expected - actual) // erasesize
                    warn(f"{dev} ({safe_label}): skipped {skipped} bad NAND block(s)")
                part.rename(dest)
                return
            warn(
                f"Unexpected nanddump length for {dev} ({safe_label}): "
                f"got {actual}, expected <= {expected}; partial dump retained at {part}"
            )
        else:
            warn(f"nanddump failed on {dev} ({safe_label}); partial dump retained at {part}")

        if not prompt_yes_no(f"Continue despite incomplete dump of {dev} ({safe_label})?"):
            raise UpgradeError(f"Flash read failed on {dev} ({safe_label})")
        return

    cmd = (
        f"set -e; p=/dev/{dev}ro; test -c \"$p\" || p=/dev/{dev}; "
        'test -c "$p"; dd if="$p" bs=65536'
    )
    with part.open("wb") as fh:
        rc = ssh.stream_to_file(cmd, fh)
    if rc == 0:
        actual = part.stat().st_size
        if actual == expected:
            part.rename(dest)
            return
        warn(
            f"Unexpected dump length for {dev} ({safe_label}): "
            f"got {actual}, expected {expected}; partial dump retained at {part}"
        )
    elif is_nand:
        warn(
            f"Flash read failed on NAND partition {dev} ({safe_label}); normal factory bad "
            f"blocks cause dd I/O errors (install nand-utils for nanddump). "
            f"Partial dump retained at {part}"
        )
    else:
        warn(f"Flash read failed on {dev} ({safe_label}); partial dump retained at {part}")

    if not prompt_yes_no(f"Continue despite failed/incomplete read of {dev} ({safe_label})?"):
        raise UpgradeError(f"Flash read failed on {dev} ({safe_label}); partial dump retained")


def backup_mtd_partitions(ssh: RouterSSH, ctx: UpgradeContext) -> None:
    """Optionally dump readable MTD partitions off-router (read-only)."""
    assert ctx.backup_dir is not None
    backup_dir = ctx.backup_dir
    flash_backup = ctx.config.flash_backup

    if not flash_backup:
        if prompt_yes_no(
            "Dump raw flash (MTD) partitions? Slow; recommended before a first or cross-series upgrade"
        ):
            flash_backup = "yes"
        else:
            flash_backup = "no"
        ctx.config.flash_backup = flash_backup

    if flash_backup == "no":
        warn("Raw flash backup skipped")
        (backup_dir / "flash-backup-skipped.txt").write_text(
            "Raw flash backup skipped\n", encoding="utf-8"
        )
        return

    log("Backing up readable MTD partitions (read-only, streamed off-router)")
    mtd_dir = backup_dir / "mtd"
    mtd_dir.mkdir(exist_ok=True)
    has_nanddump = ssh.run_ok("command -v nanddump >/dev/null")

    mtd_found = 0
    for line in (backup_dir / "proc-mtd.txt").read_text(encoding="utf-8", errors="replace").splitlines():
        match = RE_MTD_LINE.match(line)
        if match:
            mtd_found += 1
            _dump_single_mtd(
                ssh,
                mtd_dir=mtd_dir,
                dev=match.group(1),
                expected=int(match.group(2), 16),
                erasesize=int(match.group(3), 16),
                label=match.group(4),
                has_nanddump=has_nanddump,
            )
        elif line.startswith("mtd"):
            raise UpgradeError(f"Cannot interpret MTD inventory: {line}")

    if mtd_found == 0:
        warn(
            "No MTD partitions found (eMMC/block device?). "
            "Arrange a device-specific recovery backup yourself."
        )
        (backup_dir / "flash-backup-skipped.txt").write_text(
            "No MTD partitions found\n", encoding="utf-8"
        )


def write_checksums(backup_dir: Path) -> None:
    """Write SHA256SUMS covering every recovery artifact in backup_dir."""
    entries: list[str] = []
    for path in sorted(backup_dir.rglob("*")):
        if path.is_file() and path.name != "SHA256SUMS":
            rel = path.relative_to(backup_dir).as_posix()
            entries.append(f"{sha256_file(path)}  {rel}\n")
    (backup_dir / "SHA256SUMS").write_text("".join(entries), encoding="utf-8")
