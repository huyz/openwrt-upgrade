"""CLI entrypoint, argument parsing, cleanup handling, and top-level workflow."""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import signal
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from .backup import (
    backup_mtd_partitions,
    backup_router_state,
    init_backup_dir,
    write_checksums,
)
from .config import (
    Config,
    UpgradeContext,
    check_prerequisites,
    load_config_file,
)
from .firmware import detect_board, resolve_and_verify_firmware
from .packages import (
    collect_package_inventory,
    detect_custom_sources,
    inspect_tailscale,
    prepare_manifest,
)
from .restore import (
    restore_packages_and_check_services,
    run_detached_restore,
    run_post_restore_hook,
)
from .ssh import RouterSSH
from .ui import UpgradeError, info, log, warn
from .upgrade import (
    capture_and_verify_ready_backup,
    confirm_and_flash,
    deploy_router_files,
    stage_and_test_firmware,
    verify_post_boot,
    wait_for_reboot,
)

POST_FLASH_PHASES = frozenset({"flash", "reboot", "restore", "post-restore", "done"})
REBOOT_WARNING_PHASES = frozenset({"flash", "reboot", "restore", "post-restore"})


def build_parser(defaults: Config) -> argparse.ArgumentParser:
    epilog = (
        "Firmware: https://firmware-selector.openwrt.org/\n"
        "Select the detected model, release and SYSUPGRADE image, not factory/recovery,\n"
        "bootloader or installer images. Compare release notes/device migration guidance.\n\n"
        "Package manifest (/etc/custom-packages.txt on the router): one package per\n"
        'line, "# comments" allowed. A line "-name" removes a firmware package before\n'
        'installing, e.g. "-dnsmasq" together with "dnsmasq-full".'
    )
    parser = argparse.ArgumentParser(
        prog="openwrt-upgrade",
        description=(
            "Upgrade OpenWrt from a stock, prebuilt sysupgrade image and restore packages.\n"
            "With no image, offers to download the official stable image for the exact\n"
            "detected board (or a specified release). Never builds a custom image."
        ),
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to config.toml (default: config.toml in the repo directory if present)",
    )
    parser.add_argument(
        "--host",
        default=None,
        help=f"SSH destination (default: {defaults.router_user}@{defaults.router_host})",
    )
    parser.add_argument(
        "--version",
        dest="release",
        default="",
        help="Stable release for automatic download (e.g. 25.12.7)",
    )
    parser.add_argument(
        "--sha256",
        dest="expected_sha",
        default="",
        help=(
            "Expected SHA-256 for a local image. If omitted, tries official checksums "
            "and then prompts for one."
        ),
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help=f"Off-router backup root (default: {defaults.backup_root})",
    )
    parser.add_argument(
        "--download-dir",
        type=Path,
        default=None,
        help=f"Download directory (default: {defaults.download_dir})",
    )
    flash_group = parser.add_mutually_exclusive_group()
    flash_group.add_argument(
        "--flash-backup",
        action="store_true",
        help="Dump raw read-only MTD partitions (slow). Recommended before first or cross-series upgrade.",
    )
    flash_group.add_argument(
        "--skip-flash-backup",
        action="store_true",
        help="Do not dump raw flash. Configuration backup is always made.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help=f"Wait for reboot/SSH in seconds (default: {defaults.reboot_timeout})",
    )
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="Bootstrap router-side files, back up, and verify image; do not flash.",
    )
    parser.add_argument(
        "--restore-only",
        action="store_true",
        help="Retry the installed package restore helper without flashing.",
    )
    parser.add_argument(
        "firmware",
        nargs="?",
        type=Path,
        default=None,
        help="Optional local sysupgrade image path",
    )
    return parser


def parse_args_and_config(argv: list[str]) -> tuple[Config, argparse.ArgumentParser]:
    # Pre-parse --config so --help reflects values from config.toml.
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config", type=Path, default=None)
    pre_args, _ = pre.parse_known_args(argv)

    cfg = load_config_file(pre_args.config)
    parser = build_parser(cfg)
    args = parser.parse_args(argv)

    if args.host is not None:
        cfg.host = args.host
    if args.backup_dir is not None:
        cfg.backup_root = args.backup_dir.expanduser()
    if args.download_dir is not None:
        cfg.download_dir = args.download_dir.expanduser()
    if args.timeout is not None:
        cfg.reboot_timeout = args.timeout
    if args.flash_backup:
        cfg.flash_backup = "yes"
    elif args.skip_flash_backup:
        cfg.flash_backup = "no"

    cfg.firmware = args.firmware.expanduser() if args.firmware is not None else None
    cfg.release = args.release
    cfg.expected_sha = args.expected_sha
    cfg.prepare_only = args.prepare_only
    cfg.restore_only = args.restore_only
    cfg.finalize()
    return cfg, parser


def check_ssh_access(ssh: RouterSSH, cfg: Config) -> None:
    """Verify non-interactive root SSH access to an OpenWrt router with sysupgrade."""
    log(f"Checking SSH connectivity to {cfg.host} ({cfg.router_host} normally resolves to {cfg.router_ip})")
    if ssh.run_ok('test "$(id -u)" = 0 && test -f /etc/openwrt_release && command -v sysupgrade >/dev/null'):
        return

    info(
        f"\nCould not establish an authenticated root SSH session to {cfg.host}.\n\n"
        f"1. Connect to the router directly on its LAN; open http://{cfg.router_ip}/\n"
        "2. In LuCI: System > Administration > SSH Access. Check Dropbear is enabled,\n"
        "   on the LAN interface, and listening on the expected port.\n"
        "3. System > Startup: enable/start (or restart) dropbear, if necessary.\n"
        "4. In Administration > SSH Keys, add your workstation's PUBLIC key.\n"
        "   For example: cat ~/.ssh/id_ed25519.pub\n"
        "   If you do not have a key: ssh-keygen -t ed25519\n"
        f"5. Test interactively: ssh {cfg.host}\n"
        "   Verify the host key through a trusted route before trusting it.\n"
        f"6. If {cfg.router_host} does not resolve, try --host {cfg.router_user}@{cfg.router_ip}.\n"
        "   If the SSH key changed unexpectedly, investigate; do not bypass checking.\n\n"
        "Then rerun this script."
    )
    raise UpgradeError("SSH preflight failed")


def run_restore_only(ssh: RouterSSH, ctx: UpgradeContext) -> None:
    """Run only the router-side restore helper and save a timestamped log."""
    ctx.phase = "restore"
    if not ssh.test_exec("/root/restore-packages.sh"):
        raise UpgradeError("The router-side helper /root/restore-packages.sh is missing")
    ctx.config.backup_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_detached_restore(
        ssh,
        ctx.config.backup_root / f"restore-only-{stamp}.log",
        timeout=ctx.config.restore_timeout,
    )
    ctx.phase = "done"
    log("Package restoration finished")


def run_workflow(ssh: RouterSSH, ctx: UpgradeContext, parser: argparse.ArgumentParser) -> None:
    """Top-level upgrade workflow."""
    cfg = ctx.config
    if cfg.firmware is None and not cfg.restore_only:
        log("No firmware specified")
        info(
            "Open https://firmware-selector.openwrt.org/ and choose your exact device.\n"
            "Download the SYSUPGRADE image and its SHA-256. Or let this script download it."
        )

    check_ssh_access(ssh, cfg)
    if cfg.restore_only:
        run_restore_only(ssh, ctx)
        return

    detect_board(ssh, ctx)
    if not resolve_and_verify_firmware(ctx):
        parser.print_help(sys.stderr)
        return

    init_backup_dir(ctx)
    backup_router_state(ssh, ctx)
    backup_mtd_partitions(ssh, ctx)

    collect_package_inventory(ssh, ctx)
    prepare_manifest(ssh, ctx)
    inspect_tailscale(ssh, ctx)
    detect_custom_sources(ssh, ctx)
    deploy_router_files(ssh, ctx)
    capture_and_verify_ready_backup(ssh, ctx)

    stage_and_test_firmware(ssh, ctx)
    if cfg.prepare_only:
        log(f"Preparation finished without flashing. Backups: {ctx.backup_dir}")
        ctx.phase = "done"
        return

    confirm_and_flash(ssh, ctx)
    wait_for_reboot(ssh, ctx)
    verify_post_boot(ssh, ctx)
    restore_packages_and_check_services(ssh, ctx)
    run_post_restore_hook(ctx)

    ctx.phase = "done"
    log("Upgrade and package restore finished. Recheck LAN/WAN, Wi-Fi, DNS, firewall and VPN.")
    info(f"Recovery files: {ctx.backup_dir}")
    warn(
        f"The recovery files in {ctx.backup_dir} contain sensitive information and should be "
        "encrypted or securely deleted after use."
    )


def _cleanup(ssh: RouterSSH | None, ctx: UpgradeContext | None, exit_code: int) -> None:
    if ctx is None:
        return

    # Never touch the staged image once sysupgrade has been invoked.
    if ssh is not None and ctx.staged_remote_path and ctx.phase not in POST_FLASH_PHASES:
        ssh.run(f"rm -f {shlex.quote(ctx.staged_remote_path)}", capture_stderr=True)

    shutil.rmtree(ctx.work_dir, ignore_errors=True)

    if ctx.backup_dir is not None and ctx.backup_dir.is_dir():
        try:
            write_checksums(ctx.backup_dir)
        except OSError:
            pass

    if exit_code != 0:
        if ctx.backup_dir is not None:
            warn(f"Backup/work log retained at {ctx.backup_dir} (may be incomplete).")
        if ctx.phase in REBOOT_WARNING_PHASES:
            warn(
                "Do not flash again blindly. Check the router from the LAN and retry with "
                "--restore-only if it booted."
            )


def _install_signal_handlers() -> None:
    def _handle(signum: int, _frame) -> None:
        raise SystemExit(128 + signum)

    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM):
        signal.signal(sig, _handle)


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    _install_signal_handlers()

    ssh: RouterSSH | None = None
    ctx: UpgradeContext | None = None
    exit_code = 0
    try:
        cfg, parser = parse_args_and_config(sys.argv[1:] if argv is None else argv)
        check_prerequisites(cfg)
        work_dir = Path(tempfile.mkdtemp(prefix="owrt-upgrade."))
        ctx = UpgradeContext(config=cfg, work_dir=work_dir)
        ssh = RouterSSH(cfg.host)
        run_workflow(ssh, ctx, parser)
    except UpgradeError as exc:
        phase = ctx.phase if ctx is not None else "preflight"
        sys.stderr.write(f"\nERROR ({phase}): {exc}\n")
        exit_code = 1
    except SystemExit as exc:
        code = exc.code
        exit_code = code if isinstance(code, int) else 1
    except KeyboardInterrupt:
        exit_code = 130
    finally:
        _cleanup(ssh, ctx, exit_code)

    return exit_code
