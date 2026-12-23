"""Board detection, official firmware download, and SHA-256 verification."""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

from .config import (
    RE_SHA256,
    RE_STABLE_RELEASE,
    BoardInfo,
    UpgradeContext,
)
from .ssh import RouterSSH
from .ui import UpgradeError, fetch_https, info, log, prompt_yes_no, read_tty, sha256_file, warn

RE_BOARD = re.compile(r"^[A-Za-z0-9_,.+-]+$")
RE_TARGET = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
RE_IMAGE_NAME = re.compile(r"^[A-Za-z0-9_.+-]+$")
RE_RELEASE_IN_NAME = re.compile(r"^openwrt-([0-9]+\.[0-9]+\.[0-9]+)-")
RE_MAJOR_VERSION = re.compile(r"^([0-9]+)\.")

SYSUPGRADE_IMAGE_TYPES = frozenset(
    {"sysupgrade", "nand-sysupgrade", "combined", "combined-efi", "sdcard"}
)


def parse_board_json(raw: bytes) -> BoardInfo:
    """Parse and validate JSON output from `ubus call system board`."""
    try:
        data = json.loads(raw.decode("utf-8"))
        release = data["release"]
        board_name = str(data["board_name"])
        target = str(release["target"])
        version = str(release["version"])
    except (ValueError, KeyError, TypeError) as exc:
        raise UpgradeError(f"Could not parse board metadata from router: {exc}") from exc

    if not RE_BOARD.fullmatch(board_name):
        raise UpgradeError(f"Invalid board name: {board_name!r}")
    if not RE_TARGET.fullmatch(target):
        raise UpgradeError(f"Invalid target: {target!r}")
    if not version or "\n" in version:
        raise UpgradeError(f"Invalid OpenWrt release version: {version!r}")

    return BoardInfo(board_name=board_name, target=target, version=version, raw_json=raw)


def detect_board(ssh: RouterSSH, ctx: UpgradeContext) -> BoardInfo:
    """Query the router for exact board name, target, and running version."""
    res = ssh.run("ubus call system board", check=True)
    board = parse_board_json(res.stdout)
    ctx.board = board

    log(f"Detected {board.board_name}, target {board.target}, running OpenWrt {board.version}")
    selector_id = board.board_name.replace(",", "_")
    info(
        f"Device selector: https://firmware-selector.openwrt.org/?id={selector_id}&target={board.target}"
    )

    if (
        board.board_name in {"linksys,e8450-ubi", "linksys,e8450"}
        or board.board_name.startswith("belkin,rt3200")
    ):
        warn(
            "E8450/RT3200: check device-specific UBI/bootloader migration instructions "
            "before crossing release series."
        )
    return board


def select_profile_images(
    profiles_data: dict, *, board_name: str, target: str, release: str
) -> list[tuple[str, str]]:
    """Return validated (filename, sha256) pairs for the exact board profile."""
    if profiles_data.get("target") != target or profiles_data.get("version_number") != release:
        raise UpgradeError("Unexpected target or release in official profiles.json")

    board_slug = board_name.replace(",", "_")
    matches = [
        (name, profile)
        for name, profile in profiles_data.get("profiles", {}).items()
        if board_name in profile.get("supported_devices", []) or name == board_slug
    ]
    if len(matches) != 1:
        raise UpgradeError(
            "No unique exact device profile found; download the correct image manually"
        )

    images = [
        im
        for im in matches[0][1].get("images", [])
        if im.get("type") in SYSUPGRADE_IMAGE_TYPES
    ]
    if not images:
        raise UpgradeError("No sysupgrade image in exact profile; use the Firmware Selector")

    validated: list[tuple[str, str]] = []
    for im in images:
        name = str(im.get("name", ""))
        digest = str(im.get("sha256", ""))
        if not RE_IMAGE_NAME.fullmatch(name) or not RE_SHA256.fullmatch(digest):
            raise UpgradeError(f"Invalid image metadata in profiles.json: {name!r}")
        validated.append((name, digest.lower()))
    return validated


def _download_official_firmware(ctx: UpgradeContext) -> bool:
    """Interactively download the official prebuilt sysupgrade image.

    Returns False if the user declines automatic download.
    """
    cfg = ctx.config
    board = ctx.board
    assert board is not None

    if not prompt_yes_no("Automatically download a prebuilt official sysupgrade image?"):
        return False

    release = cfg.release
    if not release:
        default_release = ""
        versions_file = ctx.work_dir / "versions.json"
        if fetch_https("https://downloads.openwrt.org/.versions.json", versions_file):
            try:
                candidate = json.loads(versions_file.read_text(encoding="utf-8"))["stable_version"]
                if isinstance(candidate, str) and RE_STABLE_RELEASE.fullmatch(candidate):
                    default_release = candidate
            except (OSError, ValueError, KeyError):
                pass
        suffix = f" [{default_release}]" if default_release else ""
        try:
            chosen = read_tty(f"Release to download{suffix}: ").strip()
        except EOFError as exc:
            raise UpgradeError("No release selected") from exc
        release = chosen or default_release

    if not RE_STABLE_RELEASE.fullmatch(release):
        raise UpgradeError("A stable release number (e.g. 25.12.7) is required")
    cfg.release = release

    base_url = f"https://downloads.openwrt.org/releases/{release}/targets/{board.target}"
    profiles_file = ctx.work_dir / "profiles.json"
    if not fetch_https(f"{base_url}/profiles.json", profiles_file):
        raise UpgradeError(
            "Cannot obtain official device metadata; use a manually downloaded image"
        )

    profiles_data = json.loads(profiles_file.read_text(encoding="utf-8"))
    images = select_profile_images(
        profiles_data, board_name=board.board_name, target=board.target, release=release
    )
    for idx, (img_name, _) in enumerate(images, 1):
        info(f"{idx}) {img_name}")

    if len(images) == 1:
        selected_idx = 0
    else:
        try:
            choice = read_tty("Select the correct filesystem/image variant by number: ").strip()
        except EOFError as exc:
            raise UpgradeError("No image selected") from exc
        if not choice.isdigit() or not (1 <= int(choice) <= len(images)):
            raise UpgradeError("Invalid image selection")
        selected_idx = int(choice) - 1

    name, official_sha = images[selected_idx]
    if cfg.expected_sha and cfg.expected_sha.lower() != official_sha:
        raise UpgradeError("Supplied --sha256 digest differs from official metadata")
    cfg.expected_sha = official_sha

    cfg.download_dir.mkdir(parents=True, exist_ok=True)
    dest = cfg.download_dir / name
    if not dest.exists():
        log(f"Downloading {name} from {base_url}")
        tmp_download = ctx.work_dir / "download.bin"
        if not fetch_https(f"{base_url}/{name}", tmp_download):
            raise UpgradeError("Image download failed")
        actual_sha = sha256_file(tmp_download)
        if actual_sha != official_sha:
            raise UpgradeError("Downloaded image failed SHA-256 verification")
        # Exclusive create: never overwrite an existing firmware file.
        try:
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise UpgradeError(f"Could not save firmware (already exists): {dest}") from exc
        with os.fdopen(fd, "wb") as out_fh, tmp_download.open("rb") as in_fh:
            shutil.copyfileobj(in_fh, out_fh)
    else:
        log(f"Using existing local image: {dest}")

    cfg.firmware = dest
    return True


def parse_sha256sums(text: str, filename: str) -> str | None:
    """Look up an exact filename in an OpenWrt sha256sums file."""
    for line in text.splitlines():
        fields = line.split(None, 1)
        if (
            len(fields) == 2
            and fields[1].lstrip("*") == filename
            and RE_SHA256.fullmatch(fields[0])
        ):
            return fields[0].lower()
    return None


def check_e8450_migration_guard(board_name: str, current_version: str, target_release: str) -> None:
    """Block unsafe E8450/RT3200 sysupgrades from <=23.x directly to >=24.x."""
    if not (board_name.startswith("linksys,e8450") or board_name.startswith("belkin,rt3200")):
        return
    m_cur = RE_MAJOR_VERSION.match(current_version)
    if not m_cur or int(m_cur.group(1)) > 23:
        return
    target_major = int(target_release.split(".", 1)[0]) if target_release else None
    if target_major is None or target_major >= 24:
        raise UpgradeError(
            f"E8450/RT3200 running {current_version} needs the documented UBI installer "
            "migration before 24.10 or later. See https://openwrt.org/toh/linksys/e8450"
        )


def resolve_and_verify_firmware(ctx: UpgradeContext) -> bool:
    """Resolve the firmware image (downloading if requested) and verify its SHA-256.

    Returns False if the user declined automatic download and wants to exit cleanly.
    """
    cfg = ctx.config
    board = ctx.board
    assert board is not None

    if cfg.firmware is None:
        if not _download_official_firmware(ctx):
            return False

    firmware = cfg.firmware
    assert firmware is not None
    if not firmware.is_file() or firmware.stat().st_size == 0:
        raise UpgradeError(f"Firmware is not a nonempty local file: {firmware}")

    name = firmware.name
    target_release = cfg.release
    m_rel = RE_RELEASE_IN_NAME.match(name)
    if m_rel:
        target_release = m_rel.group(1)

    check_e8450_migration_guard(board.board_name, board.version, target_release)

    expected_sha = cfg.expected_sha
    if not expected_sha and m_rel:
        version_from_name = m_rel.group(1)
        sums_file = ctx.work_dir / "sha256sums"
        url = f"https://downloads.openwrt.org/releases/{version_from_name}/targets/{board.target}/sha256sums"
        if fetch_https(url, sums_file):
            found = parse_sha256sums(sums_file.read_text(encoding="utf-8", errors="replace"), name)
            if found:
                expected_sha = found

    if not expected_sha:
        try:
            expected_sha = read_tty(
                "Paste the trusted official SHA-256 for this exact image: "
            ).strip()
        except EOFError as exc:
            raise UpgradeError("Checksum required") from exc

    if not RE_SHA256.fullmatch(expected_sha):
        raise UpgradeError("A valid SHA-256 (64 hex chars) is required")
    expected_sha = expected_sha.lower()

    actual_sha = sha256_file(firmware)
    if actual_sha != expected_sha:
        raise UpgradeError(
            f"Local firmware checksum mismatch (expected {expected_sha}, got {actual_sha})"
        )

    ctx.firmware = firmware
    ctx.firmware_name = name
    ctx.expected_sha = expected_sha
    ctx.target_release = target_release
    log(f"Firmware integrity verified: {expected_sha}")
    return True
