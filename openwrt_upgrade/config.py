"""Configuration loading, validation, and runtime context dataclasses."""

from __future__ import annotations

import os
import re
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .ui import UpgradeError

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config.toml"
ROUTER_RESTORE_TEMPLATE = REPO_ROOT / "router" / "restore-packages.sh"

RE_HOST = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_.@:-]*$")
RE_STABLE_RELEASE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
RE_VERSION_BOUND = re.compile(r"^[0-9]+(?:\.[0-9]+(?:\.[0-9]+)?)?$")
RE_SHA256 = re.compile(r"^[a-fA-F0-9]{64}$")

VALID_GUARD_ACTIONS = frozenset({"block", "warn"})
GUARD_ALLOWED_KEYS = frozenset(
    {"boards", "targets", "from_max", "to_min", "action", "message", "url"}
)


@dataclass(frozen=True)
class MigrationGuard:
    """Declarative rule for warning or blocking risky board/target upgrades."""

    boards: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()
    from_max: str = ""
    to_min: str = ""
    action: str = "block"  # "block" | "warn"
    message: str = ""
    url: str = ""

    def validate(self) -> None:
        if not self.boards and not self.targets:
            raise UpgradeError(
                "Migration guard must specify at least one pattern in 'boards' or 'targets'"
            )
        for field_name, patterns in (("boards", self.boards), ("targets", self.targets)):
            for pat in patterns:
                if not pat or "\n" in pat:
                    raise UpgradeError(
                        f"Invalid migration guard {field_name} pattern: {pat!r}"
                    )
        if self.from_max and not RE_VERSION_BOUND.fullmatch(self.from_max):
            raise UpgradeError(
                f"Invalid migration guard from_max version: {self.from_max!r} "
                "(expected e.g. '23', '23.05', or '23.05.5')"
            )
        if self.to_min and not RE_VERSION_BOUND.fullmatch(self.to_min):
            raise UpgradeError(
                f"Invalid migration guard to_min version: {self.to_min!r} "
                "(expected e.g. '24', '24.10', or '24.10.0')"
            )
        if self.action not in VALID_GUARD_ACTIONS:
            raise UpgradeError(
                f"Invalid migration guard action: {self.action!r} (expected 'block' or 'warn')"
            )
        if not self.message.strip():
            raise UpgradeError("Migration guard must specify a non-empty 'message'")
        if "\n" in self.url:
            raise UpgradeError(f"Invalid migration guard url: {self.url!r}")


BUILTIN_MIGRATION_GUARDS: tuple[MigrationGuard, ...] = (
    MigrationGuard(
        boards=("linksys,e8450", "linksys,e8450-ubi", "belkin,rt3200*"),
        action="warn",
        message=(
            "E8450/RT3200: check device-specific UBI/bootloader migration instructions "
            "before crossing release series."
        ),
    ),
    MigrationGuard(
        boards=("linksys,e8450*", "belkin,rt3200*"),
        from_max="23",
        to_min="24",
        action="block",
        message=(
            "E8450/RT3200 needs the documented UBI installer migration before "
            "24.10 or later."
        ),
        url="https://openwrt.org/toh/linksys/e8450",
    ),
)


@dataclass
class Config:
    """User-configurable settings loaded from config.toml and CLI overrides."""

    router_host: str = "openwrt.lan"
    router_ip: str = "192.168.1.1"
    router_user: str = "root"
    host: str = ""  # Resolved to f"{router_user}@{router_host}" unless overridden

    backup_root: Path = field(default_factory=lambda: Path("~/openwrt-backups").expanduser())
    download_dir: Path = field(default_factory=lambda: Path("~/openwrt-firmware").expanduser())
    require_existing_dir: Path | None = None
    post_restore: Path | None = None

    sysupgrade_keep_extra: list[str] = field(default_factory=list)
    reboot_timeout: int = 600
    restore_timeout: int = 1800
    builtin_migration_guards: bool = True
    migration_guards: list[MigrationGuard] = field(default_factory=list)

    # Per-run CLI options
    firmware: Path | None = None
    release: str = ""
    expected_sha: str = ""
    flash_backup: str = ""  # "yes" | "no" | "" (prompt)
    prepare_only: bool = False
    restore_only: bool = False

    def effective_migration_guards(self) -> list[MigrationGuard]:
        """Return built-in guards (if enabled) followed by user-configured guards."""
        guards: list[MigrationGuard] = []
        if self.builtin_migration_guards:
            guards.extend(BUILTIN_MIGRATION_GUARDS)
        guards.extend(self.migration_guards)
        return guards

    def finalize(self) -> None:
        """Resolve derived fields and validate configuration."""
        if not self.host:
            self.host = f"{self.router_user}@{self.router_host}"

        if not RE_HOST.fullmatch(self.host):
            raise UpgradeError(f"Invalid SSH destination: {self.host}")
        if self.reboot_timeout < 1:
            raise UpgradeError("Timeout must be a positive integer")
        if self.restore_timeout < 1:
            raise UpgradeError("Restore timeout must be a positive integer")
        if self.release and not RE_STABLE_RELEASE.fullmatch(self.release):
            raise UpgradeError("Use a stable release number (e.g. 25.12.7), not a snapshot")
        if self.firmware and self.release:
            raise UpgradeError("--version is only for automatic downloads")
        if self.expected_sha and not RE_SHA256.fullmatch(self.expected_sha):
            raise UpgradeError("Invalid SHA-256 (expected 64 hexadecimal characters)")
        if self.restore_only and (
            self.firmware
            or self.release
            or self.expected_sha
            or self.flash_backup
            or self.prepare_only
        ):
            raise UpgradeError("--restore-only cannot be combined with firmware or flash options")

        for extra_path in self.sysupgrade_keep_extra:
            if not extra_path.startswith("/") or "\n" in extra_path or "'" in extra_path:
                raise UpgradeError(f"Invalid sysupgrade_keep_extra entry: {extra_path!r}")

        for guard in self.migration_guards:
            guard.validate()


@dataclass
class BoardInfo:
    """Validated metadata returned by `ubus call system board`."""

    board_name: str
    target: str
    version: str
    raw_json: bytes


@dataclass
class TailscaleInfo:
    """Detected Tailscale installation, state path, and service policy."""

    installed: bool = False
    state_path: str = ""
    enabled: bool = False
    running: bool = False


@dataclass
class UpgradeContext:
    """Mutable runtime state shared cleanly across upgrade phases."""

    config: Config
    work_dir: Path
    phase: str = "preflight"

    board: BoardInfo | None = None
    firmware: Path | None = None
    firmware_name: str = ""
    expected_sha: str = ""
    target_release: str = ""

    backup_dir: Path | None = None
    pkg_manager: str = ""  # "apk" | "opkg"
    manifest_path: Path | None = None
    tailscale: TailscaleInfo = field(default_factory=TailscaleInfo)
    custom_sources: list[str] = field(default_factory=list)
    keep_files: list[str] = field(default_factory=list)
    keep_extra_present: list[str] = field(default_factory=list)

    staged_remote_path: str = ""
    boot_id_before: str = ""


def _resolve_path(raw: str, *, base_dir: Path) -> Path:
    expanded = Path(raw).expanduser()
    if expanded.is_absolute():
        return expanded
    return (base_dir / expanded).resolve()


def _parse_migration_guard(entry: object, index: int) -> MigrationGuard:
    if not isinstance(entry, dict):
        raise UpgradeError(f"migration_guards[{index}] must be a table")
    unknown = set(entry) - GUARD_ALLOWED_KEYS
    if unknown:
        keys = ", ".join(sorted(unknown))
        raise UpgradeError(f"Unknown key(s) in migration_guards[{index}]: {keys}")

    def _str_list(key: str) -> tuple[str, ...]:
        val = entry.get(key, [])
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise UpgradeError(f"migration_guards[{index}].{key} must be a list of strings")
        return tuple(val)

    def _str_opt(key: str, default: str = "") -> str:
        val = entry.get(key, default)
        if not isinstance(val, str):
            raise UpgradeError(f"migration_guards[{index}].{key} must be a string")
        return val

    guard = MigrationGuard(
        boards=_str_list("boards"),
        targets=_str_list("targets"),
        from_max=_str_opt("from_max"),
        to_min=_str_opt("to_min"),
        action=_str_opt("action", "block"),
        message=_str_opt("message"),
        url=_str_opt("url"),
    )
    guard.validate()
    return guard


def load_config_file(config_path: Path | None) -> Config:
    """Load Config from a TOML file, falling back to defaults if none exists."""
    cfg = Config()
    if config_path is None:
        if not DEFAULT_CONFIG_PATH.exists():
            return cfg
        config_path = DEFAULT_CONFIG_PATH
    elif not config_path.is_file():
        raise UpgradeError(f"Config file not found: {config_path}")

    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise UpgradeError(f"Failed to read config {config_path}: {exc}") from exc

    base_dir = config_path.resolve().parent

    router = data.get("router", {})
    if not isinstance(router, dict):
        raise UpgradeError("[router] section must be a table")
    if "host" in router:
        cfg.router_host = str(router["host"])
    if "ip" in router:
        cfg.router_ip = str(router["ip"])
    if "user" in router:
        cfg.router_user = str(router["user"])

    paths = data.get("paths", {})
    if not isinstance(paths, dict):
        raise UpgradeError("[paths] section must be a table")
    if paths.get("backup_dir"):
        cfg.backup_root = _resolve_path(str(paths["backup_dir"]), base_dir=base_dir)
    if paths.get("download_dir"):
        cfg.download_dir = _resolve_path(str(paths["download_dir"]), base_dir=base_dir)
    if paths.get("require_existing_dir"):
        cfg.require_existing_dir = _resolve_path(
            str(paths["require_existing_dir"]), base_dir=base_dir
        )
    if paths.get("post_restore"):
        cfg.post_restore = _resolve_path(str(paths["post_restore"]), base_dir=base_dir)

    upgrade = data.get("upgrade", {})
    if not isinstance(upgrade, dict):
        raise UpgradeError("[upgrade] section must be a table")
    if "sysupgrade_keep_extra" in upgrade:
        extras = upgrade["sysupgrade_keep_extra"]
        if not isinstance(extras, list) or not all(isinstance(x, str) for x in extras):
            raise UpgradeError("upgrade.sysupgrade_keep_extra must be a list of strings")
        cfg.sysupgrade_keep_extra = list(extras)
    if "reboot_timeout" in upgrade:
        cfg.reboot_timeout = int(upgrade["reboot_timeout"])
    if "restore_timeout" in upgrade:
        cfg.restore_timeout = int(upgrade["restore_timeout"])
    if "builtin_migration_guards" in upgrade:
        val = upgrade["builtin_migration_guards"]
        if not isinstance(val, bool):
            raise UpgradeError("upgrade.builtin_migration_guards must be a boolean")
        cfg.builtin_migration_guards = val

    raw_guards = data.get("migration_guards", [])
    if not isinstance(raw_guards, list):
        raise UpgradeError("[[migration_guards]] must be an array of tables")
    cfg.migration_guards = [
        _parse_migration_guard(entry, idx) for idx, entry in enumerate(raw_guards)
    ]

    return cfg


def check_prerequisites(cfg: Config) -> None:
    """Verify external tools, router template, and writable backup/download paths."""
    for tool in ("ssh", "curl"):
        if shutil.which(tool) is None:
            raise UpgradeError(f"Required program not found: {tool}")

    if not ROUTER_RESTORE_TEMPLATE.is_file():
        raise UpgradeError(f"Missing router restore script template: {ROUTER_RESTORE_TEMPLATE}")

    if cfg.require_existing_dir is not None:
        if not (cfg.require_existing_dir.is_dir() and os.access(cfg.require_existing_dir, os.W_OK)):
            raise UpgradeError(
                f"Required base directory does not exist or is not writable: {cfg.require_existing_dir}"
            )

    for target_dir in (cfg.backup_root, cfg.download_dir):
        ancestor = target_dir
        while not ancestor.exists() and ancestor != ancestor.parent:
            ancestor = ancestor.parent
        if not (ancestor.is_dir() and os.access(ancestor, os.W_OK)):
            raise UpgradeError(f"Directory not writable: {ancestor}")
