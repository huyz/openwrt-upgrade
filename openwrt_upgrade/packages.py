"""Package inventory, manifest management, Tailscale & custom-source detection."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from .config import TailscaleInfo, UpgradeContext
from .ssh import RouterSSH
from .ui import UpgradeError, append_lines_cleanly, info, log, prompt_yes_no, warn

RE_PKG_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+_.-]*$")
RE_TAILSCALE_STATE = re.compile(r"^/[A-Za-z0-9_./+-]+$")
RE_CUSTOM_SOURCE = re.compile(r"^/etc/(opkg|apk)/[A-Za-z0-9_.+@/-]+$")
RE_SERIES = re.compile(r"^[0-9]+\.[0-9]+$")
VOLATILE_PREFIXES = ("/tmp/", "/var/", "/run/", "/dev/", "/proc/", "/sys/")

DISCOVER_CUSTOM_SOURCES_SH = r"""
for f in /etc/opkg/customfeeds.conf /etc/apk/repositories.d/*; do
    test -f "$f" && ! test -L "$f" || continue
    case "$f" in */distfeeds.list) continue ;; esac
    grep -q "^[[:space:]]*[^#[:space:]]" "$f" && printf "%s\n" "$f"
done
if test -f /etc/apk/repositories && ! test -L /etc/apk/repositories \
        && grep -q "^[[:space:]]*[^#[:space:]]" /etc/apk/repositories; then
    if ! test -d /rom/etc || ! cmp -s /etc/apk/repositories /rom/etc/apk/repositories 2>/dev/null; then
        printf "%s\n" /etc/apk/repositories
    fi
fi
if test -d /rom/etc; then
    for f in /etc/opkg/keys/* /etc/apk/keys/*; do
        test -f "$f" && ! test -L "$f" || continue
        cmp -s "$f" "/rom$f" 2>/dev/null || printf "%s\n" "$f"
    done
fi
:
"""


def parse_installed_packages(pm: str, db_text: str) -> set[str]:
    """Extract installed package names from an apk or opkg database dump."""
    if pm == "apk":
        raw = re.findall(r"^P:([^\n]+)$", db_text, re.MULTILINE)
    else:
        raw = []
        for stanza in re.split(r"\n\s*\n", db_text):
            status = re.search(r"^Status:\s+([^\n]+)$", stanza, re.MULTILINE)
            name = re.search(r"^Package:\s+(\S+)$", stanza, re.MULTILINE)
            if status and name and status.group(1).split()[-1] == "installed":
                raw.append(name.group(1))
    return {p for p in raw if RE_PKG_NAME.fullmatch(p)}


def parse_explicit_roots(pm: str, live_db_text: str, apk_world_text: str = "") -> set[str]:
    """Identify likely user-requested (non-auto-installed) package names."""
    if pm == "apk":
        roots = set()
        for line in apk_world_text.splitlines():
            token = re.split(r"[<>=~@]", line.strip(), maxsplit=1)[0]
            if token:
                roots.add(token)
        return roots

    roots = set()
    for stanza in re.split(r"\n\s*\n", live_db_text):
        status = re.search(r"^Status:\s+([^\n]+)$", stanza, re.MULTILINE)
        name = re.search(r"^Package:\s+(\S+)$", stanza, re.MULTILINE)
        auto = re.search(r"^Auto-Installed:\s+yes$", stanza, re.MULTILINE)
        if status and name and "user" in status.group(1).split() and not auto:
            roots.add(name.group(1))
    return roots


def _write_pkg_list(path: Path, names: set[str]) -> None:
    path.write_text("".join(f"{name}\n" for name in sorted(names)), encoding="utf-8")


def collect_package_inventory(ssh: RouterSSH, ctx: UpgradeContext) -> None:
    """Detect apk/opkg, snapshot live & ROM databases, and compute package diffs."""
    ctx.phase = "bootstrap"
    assert ctx.backup_dir is not None
    backup_dir = ctx.backup_dir

    log("Collecting package inventory")
    pm_res = ssh.run(
        "if command -v apk >/dev/null; then echo apk; "
        "elif command -v opkg >/dev/null; then echo opkg; else exit 1; fi",
        check=True,
    )
    pm = pm_res.text.strip()
    if pm not in {"apk", "opkg"}:
        raise UpgradeError(f"Unsupported package manager: {pm!r}")
    ctx.pkg_manager = pm

    apk_world_text = ""
    if pm == "apk":
        live_db_path = "/lib/apk/db/installed"
        world_bytes = ssh.read_file("/etc/apk/world", check=True)
        (backup_dir / "apk-world-before.txt").write_bytes(world_bytes)
        apk_world_text = world_bytes.decode("utf-8", errors="replace")
    else:
        live_db_path = "/usr/lib/opkg/status"

    live_bytes = ssh.read_file(live_db_path, check=True)
    (backup_dir / "packages-live.db").write_bytes(live_bytes)

    rom_res = ssh.run(f"cat {shlex.quote('/rom' + live_db_path)}", capture_stderr=True)
    if rom_res.returncode != 0:
        warn("No original ROM package database; automatic package detection is unavailable.")
        rom_bytes = b""
    else:
        rom_bytes = rom_res.stdout
    (backup_dir / "packages-rom.db").write_bytes(rom_bytes)

    live_text = live_bytes.decode("utf-8", errors="replace")
    rom_text = rom_bytes.decode("utf-8", errors="replace")

    live = parse_installed_packages(pm, live_text)
    rom = parse_installed_packages(pm, rom_text)
    if not live:
        raise UpgradeError("Cannot parse the installed package database")

    _write_pkg_list(backup_dir / "packages-installed.txt", live)
    _write_pkg_list(backup_dir / "packages-rom.txt", rom)
    _write_pkg_list(backup_dir / "packages-extra.txt", (live - rom) if rom else set())
    _write_pkg_list(backup_dir / "packages-removed-rom.txt", rom - live)
    if rom:
        roots = parse_explicit_roots(pm, live_text, apk_world_text)
        _write_pkg_list(backup_dir / "packages-explicit-extra.txt", (live - rom) & roots)


def normalize_manifest_entries(text: str) -> set[str]:
    """Return stripped non-comment lines from a package manifest."""
    entries = set()
    for line in text.splitlines():
        entry = line.split("#", 1)[0].strip()
        if entry:
            entries.add(entry)
    return entries


def validate_manifest(manifest_path: Path) -> tuple[set[str], set[str]]:
    """Validate manifest syntax and ensure no package is both added and removed."""
    adds: set[str] = set()
    removes: set[str] = set()
    for lineno, raw_line in enumerate(manifest_path.read_text(encoding="utf-8").splitlines(), 1):
        entry = raw_line.split("#", 1)[0].strip()
        if not entry:
            continue
        is_remove = entry.startswith("-")
        name = entry[1:] if is_remove else entry
        if not RE_PKG_NAME.fullmatch(name):
            raise UpgradeError(
                f"Manifest line {lineno}: expected a single plain package name, "
                "or -name to remove one"
            )
        (removes if is_remove else adds).add(name)

    conflicts = adds & removes
    if conflicts:
        raise UpgradeError(
            "Manifest both installs and removes: " + " ".join(sorted(conflicts))
        )
    return adds, removes


def _read_lines_if_present(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def prepare_manifest(ssh: RouterSSH, ctx: UpgradeContext) -> Path:
    """Load or seed /etc/custom-packages.txt, offer updates, and allow interactive editing."""
    assert ctx.backup_dir is not None
    backup_dir = ctx.backup_dir
    manifest = backup_dir / "custom-packages.txt"

    explicit_extra = _read_lines_if_present(backup_dir / "packages-explicit-extra.txt")
    all_extra = _read_lines_if_present(backup_dir / "packages-extra.txt")
    rom_pkgs = _read_lines_if_present(backup_dir / "packages-rom.txt")
    removed_rom = _read_lines_if_present(backup_dir / "packages-removed-rom.txt")

    if ssh.test_file("/etc/custom-packages.txt"):
        log("Existing custom package manifest found (not automatically replaced with dependencies)")
        manifest.write_bytes(ssh.read_file("/etc/custom-packages.txt", check=True))
        shutil.copy2(manifest, backup_dir / "custom-packages.original.txt")

        existing = normalize_manifest_entries(manifest.read_text(encoding="utf-8"))
        missing_adds = [p for p in explicit_extra if p not in existing]
        if missing_adds:
            info("\nExplicitly installed non-ROM packages not listed in the manifest:")
            for pkg in missing_adds:
                info(f"  {pkg}")
            if prompt_yes_no("Add these packages to the manifest?"):
                append_lines_cleanly(manifest, missing_adds)

        missing_removals = [p for p in removed_rom if f"-{p}" not in existing]
        if missing_removals:
            info(
                '\nFirmware packages removed on the router but not listed as "-name" in the manifest:'
            )
            for pkg in missing_removals:
                info(f"  {pkg}")
            if prompt_yes_no("Add these as removal lines to the manifest?"):
                append_lines_cleanly(manifest, [f"-{p}" for p in missing_removals])
    else:
        log("Creating an initial package manifest")
        lines = [
            "# Packages to reinstall after sysupgrade, one name per line.",
            "# Dependencies are installed automatically; list only what you want.",
            '# "-name" removes a leaf firmware package first (e.g. -dnsmasq for dnsmasq-full;',
            "# shared-library swaps with reverse dependencies must be handled manually).",
        ]
        if explicit_extra:
            lines.append("# Seeded from explicitly installed non-firmware packages.")
            lines.extend(explicit_extra)
        elif all_extra:
            lines.extend(
                [
                    "# Seeded from ALL non-firmware packages, dependencies included: prune them,",
                    "# especially libraries with version numbers in their names.",
                ]
            )
            lines.extend(all_extra)
        elif rom_pkgs:
            lines.append("# No non-firmware packages detected.")
        else:
            lines.append("# No ROM baseline: fill in required packages manually.")

        if removed_rom:
            lines.append("# Firmware packages removed on this router:")
            lines.extend(f"-{p}" for p in removed_rom)

        manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")

    info("\nFull non-ROM inventory (includes dependencies):")
    info((backup_dir / "packages-extra.txt").read_text(encoding="utf-8").rstrip("\n"))
    if (backup_dir / "packages-explicit-extra.txt").is_file():
        info("\nLikely explicitly requested non-ROM packages (metadata is imperfect):")
        info((backup_dir / "packages-explicit-extra.txt").read_text(encoding="utf-8").rstrip("\n"))
    if removed_rom:
        info("\nFirmware packages removed on this router:")
        info("\n".join(removed_rom))
    info("\nCurrent manifest:")
    info(manifest.read_text(encoding="utf-8").rstrip("\n"))

    if prompt_yes_no("Edit the package manifest before continuing?"):
        editor_raw = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
        editor_args = shlex.split(editor_raw) or ["vi"]
        with open("/dev/tty", "rb") as tty_in, open("/dev/tty", "wb") as tty_out:
            subprocess.run([*editor_args, str(manifest)], stdin=tty_in, stdout=tty_out, check=True)

    ctx.manifest_path = manifest
    return manifest


def inspect_tailscale(ssh: RouterSSH, ctx: UpgradeContext) -> None:
    """Detect Tailscale state file and enable/run policy, and back up identity."""
    assert ctx.backup_dir is not None
    assert ctx.manifest_path is not None

    if not ssh.run_ok("command -v tailscaled >/dev/null || command -v tailscale >/dev/null"):
        ctx.tailscale = TailscaleInfo(installed=False)
        return

    log("Inspecting Tailscale state")
    res = ssh.run(
        'uci -q get tailscale.settings.state_file || printf "%s\\n" /etc/tailscale/tailscaled.state',
        check=True,
    )
    state_path = res.text.strip()
    if (
        not RE_TAILSCALE_STATE.fullmatch(state_path)
        or "/../" in state_path
        or state_path.endswith("/..")
        or state_path == "/"
    ):
        raise UpgradeError("Unsupported Tailscale state backend/path; arrange preservation manually")
    if state_path.startswith(VOLATILE_PREFIXES):
        raise UpgradeError(f"Tailscale state is on a volatile or special filesystem: {state_path}")

    preserved_state = ""
    if ssh.test_nonempty(state_path):
        resolved = ssh.run(f"readlink -f {shlex.quote(state_path)}", check=True).text.strip()
        if resolved != state_path:
            raise UpgradeError(
                "Tailscale state uses a symlink or noncanonical path; review preservation manually"
            )
        log(f"Preserving Tailscale state at {state_path} (contents not printed)")
        (ctx.backup_dir / "tailscaled.state").write_bytes(ssh.read_file(state_path, check=True))
        preserved_state = state_path
    else:
        warn(f"Tailscale is installed but no nonempty state file was found at {state_path}.")
        if not prompt_yes_no("Continue without an existing Tailscale identity?"):
            raise UpgradeError("Tailscale state must be resolved first")

    enabled = ssh.run_ok("test -x /etc/init.d/tailscale && /etc/init.d/tailscale enabled")
    running = ssh.run_ok("pidof tailscaled >/dev/null")
    ctx.tailscale = TailscaleInfo(
        installed=True,
        state_path=preserved_state,
        enabled=enabled,
        running=running,
    )

    manifest_text = ctx.manifest_path.read_text(encoding="utf-8")
    if not re.search(r"^[ \t]*tailscale(d)?[ \t]*(#.*)?$", manifest_text, re.MULTILINE):
        warn("Tailscale is installed but not in the desired manifest.")
        if prompt_yes_no("Add tailscale to the manifest?"):
            append_lines_cleanly(ctx.manifest_path, ["tailscale"])


def detect_custom_sources(ssh: RouterSSH, ctx: UpgradeContext) -> None:
    """Find custom package feeds and added signing keys that should be preserved."""
    assert ctx.board is not None
    res = ssh.run_sh(DISCOVER_CUSTOM_SOURCES_SH, check=True)
    sources: list[str] = []
    for line in res.text.splitlines():
        path = line.strip()
        if not path:
            continue
        if not RE_CUSTOM_SOURCE.fullmatch(path) or ".." in path:
            raise UpgradeError(f"Unexpected package source path: {path}")
        sources.append(path)

    ctx.custom_sources = sources
    if not sources:
        return

    log("Custom package sources/keys found; they will be preserved")
    for path in sources:
        info(f"  {path}")

    current_series = ".".join(ctx.board.version.split(".")[:2])
    target_series = ".".join(ctx.target_release.split(".")[:2]) if ctx.target_release else ""
    for path in sources:
        if "/keys/" in path:
            continue
        if (
            RE_SERIES.fullmatch(current_series)
            and target_series != current_series
            and ssh.run_ok(f"grep -Fq {shlex.quote(current_series)} {shlex.quote(path)}")
        ):
            warn(
                f"{path} mentions release {current_series}; update it for "
                f"{target_series or 'the new release'} after upgrading, then rerun --restore-only."
            )

    target_major = int(ctx.target_release.split(".", 1)[0]) if ctx.target_release else None
    if ctx.pkg_manager == "opkg" and (target_major is None or target_major >= 25):
        warn(
            "If the new release uses apk instead of opkg, opkg feeds and usign keys are ignored; "
            "add apk repositories/keys under /etc/apk/ after upgrading, then rerun --restore-only."
        )
