"""Unit tests for openwrt_upgrade (stdlib only, no live router required)."""

from __future__ import annotations

import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from openwrt_upgrade.backup import write_checksums
from openwrt_upgrade.config import (
    BUILTIN_MIGRATION_GUARDS,
    BoardInfo,
    Config,
    MigrationGuard,
    load_config_file,
)
from openwrt_upgrade.firmware import (
    check_migration_guards,
    emit_board_warnings,
    parse_board_json,
    parse_sha256sums,
    parse_version_tuple,
    select_profile_images,
)
from openwrt_upgrade.packages import (
    normalize_manifest_entries,
    parse_explicit_roots,
    parse_installed_packages,
    validate_manifest,
)
from openwrt_upgrade.ui import UpgradeError, append_lines_cleanly, sha256_file
from openwrt_upgrade.upgrade import verify_sysupgrade_archive


class ConfigTests(unittest.TestCase):
    def test_load_toml_and_finalize(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                '[router]\nhost = "router.lan"\nip = "10.0.0.1"\nuser = "root"\n'
                '[paths]\nbackup_dir = "./backups"\ndownload_dir = "./fw"\n'
                'post_restore = "./post-restore"\n'
                '[upgrade]\nsysupgrade_keep_extra = ["/root/.profile"]\n'
                "reboot_timeout = 300\nrestore_timeout = 900\n",
                encoding="utf-8",
            )
            cfg = load_config_file(cfg_path)
            cfg.finalize()
            self.assertEqual(cfg.host, "root@router.lan")
            self.assertEqual(cfg.router_ip, "10.0.0.1")
            self.assertEqual(cfg.backup_root, (Path(tmp) / "backups").resolve())
            self.assertEqual(cfg.post_restore, (Path(tmp) / "post-restore").resolve())
            self.assertEqual(cfg.sysupgrade_keep_extra, ["/root/.profile"])
            self.assertEqual(cfg.reboot_timeout, 300)
            self.assertEqual(cfg.restore_timeout, 900)

    def test_rejects_conflicting_cli_options(self) -> None:
        cfg = Config(restore_only=True, prepare_only=True)
        with self.assertRaises(UpgradeError):
            cfg.finalize()

        cfg2 = Config(firmware=Path("fw.bin"), release="24.10.0")
        with self.assertRaises(UpgradeError):
            cfg2.finalize()

        cfg3 = Config(release="SNAPSHOT")
        with self.assertRaises(UpgradeError):
            cfg3.finalize()

    def test_load_migration_guards_from_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                "[upgrade]\n"
                "builtin_migration_guards = false\n"
                "[[migration_guards]]\n"
                'boards = ["glinet,gl-mt6000*"]\n'
                'targets = ["mediatek/filogic"]\n'
                'from_max = "23.05"\n'
                'to_min = "24.10"\n'
                'action = "block"\n'
                'message = "Custom migration required."\n'
                'url = "https://example.invalid/migration"\n',
                encoding="utf-8",
            )
            cfg = load_config_file(cfg_path)
            cfg.finalize()
            self.assertFalse(cfg.builtin_migration_guards)
            self.assertEqual(len(cfg.migration_guards), 1)
            self.assertEqual(cfg.effective_migration_guards(), cfg.migration_guards)
            guard = cfg.migration_guards[0]
            self.assertEqual(guard.boards, ("glinet,gl-mt6000*",))
            self.assertEqual(guard.targets, ("mediatek/filogic",))
            self.assertEqual(guard.from_max, "23.05")
            self.assertEqual(guard.to_min, "24.10")
            self.assertEqual(guard.action, "block")
            self.assertEqual(guard.url, "https://example.invalid/migration")

    def test_rejects_invalid_migration_guards(self) -> None:
        # Neither boards nor targets specified
        with self.assertRaises(UpgradeError):
            MigrationGuard(message="Missing matchers").validate()

        # Bad version bound
        with self.assertRaises(UpgradeError):
            MigrationGuard(boards=("foo,bar",), from_max="23.x", message="Bad bound").validate()

        # Bad action
        with self.assertRaises(UpgradeError):
            MigrationGuard(boards=("foo,bar",), action="ignore", message="Bad action").validate()

        # Unknown TOML key (e.g. typo `board` instead of `boards`)
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                '[[migration_guards]]\nboard = ["foo,bar"]\nmessage = "Typo"\n',
                encoding="utf-8",
            )
            with self.assertRaises(UpgradeError):
                load_config_file(cfg_path)


class FirmwareTests(unittest.TestCase):
    def test_parse_board_json(self) -> None:
        raw = b'{"board_name": "linksys,e8450-ubi", "release": {"target": "mediatek/mt7622", "version": "24.10.0"}}'
        board = parse_board_json(raw)
        self.assertEqual(board.board_name, "linksys,e8450-ubi")
        self.assertEqual(board.target, "mediatek/mt7622")
        self.assertEqual(board.version, "24.10.0")

    def test_select_profile_images(self) -> None:
        sha = "a" * 64
        profiles = {
            "target": "mediatek/mt7622",
            "version_number": "24.10.1",
            "profiles": {
                "linksys_e8450-ubi": {
                    "supported_devices": ["linksys,e8450-ubi"],
                    "images": [
                        {"type": "factory", "name": "factory.bin", "sha256": sha},
                        {"type": "sysupgrade", "name": "openwrt-24.10.1-sysupgrade.itb", "sha256": sha},
                    ],
                }
            },
        }
        imgs = select_profile_images(
            profiles,
            board_name="linksys,e8450-ubi",
            target="mediatek/mt7622",
            release="24.10.1",
        )
        self.assertEqual(imgs, [("openwrt-24.10.1-sysupgrade.itb", sha)])

    def test_parse_sha256sums(self) -> None:
        sha = "0123456789abcdef" * 4
        text = f"{sha} *openwrt-24.10.1-sysupgrade.itb\n"
        self.assertEqual(parse_sha256sums(text, "openwrt-24.10.1-sysupgrade.itb"), sha)
        self.assertIsNone(parse_sha256sums(text, "other.bin"))

    def test_builtin_e8450_migration_guard(self) -> None:
        def _board(name: str, version: str, target: str = "mediatek/mt7622") -> BoardInfo:
            return BoardInfo(board_name=name, target=target, version=version, raw_json=b"{}")

        # Early advisory warning fires for E8450/RT3200, not unrelated boards
        self.assertEqual(len(emit_board_warnings(_board("linksys,e8450-ubi", "24.10.0"))), 1)
        self.assertEqual(len(emit_board_warnings(_board("belkin,rt3200", "23.05.5"))), 1)
        self.assertEqual(emit_board_warnings(_board("glinet,gl-mt6000", "23.05.5")), [])

        # <=23.x -> >=24.x (or unknown target) is blocked
        with self.assertRaises(UpgradeError):
            check_migration_guards(_board("linksys,e8450-ubi", "23.05.5"), "24.10.0")
        with self.assertRaises(UpgradeError):
            check_migration_guards(_board("belkin,rt3200", "23.05.5"), "")

        # 24.x -> 25.x is allowed
        self.assertEqual(
            check_migration_guards(_board("linksys,e8450-ubi", "24.10.0"), "25.12.0"), []
        )
        # 23.x -> 23.x is allowed
        self.assertEqual(
            check_migration_guards(_board("linksys,e8450-ubi", "23.05.4"), "23.05.5"), []
        )
        # Unrelated board is unaffected
        self.assertEqual(
            check_migration_guards(_board("glinet,gl-mt6000", "23.05.5"), "24.10.0"), []
        )

    def test_custom_migration_guards_matching_and_versions(self) -> None:
        self.assertEqual(parse_version_tuple("23.05.5"), (23, 5, 5))
        self.assertEqual(parse_version_tuple("23.05-SNAPSHOT"), (23, 5))
        self.assertIsNone(parse_version_tuple("SNAPSHOT"))

        guards = [
            MigrationGuard(
                targets=("ramips/*",),
                from_max="23.05",
                to_min="24.10",
                action="block",
                message="DSA migration needed.",
                url="https://example.invalid/dsa",
            ),
            MigrationGuard(
                boards=("vendor,router-*",),
                to_min="25.0",
                action="warn",
                message="Check flash layout.",
            ),
            MigrationGuard(
                boards=("vendor,router-*",),
                action="warn",
                message="Always back up factory partition.",
            ),
        ]

        ramips_board = BoardInfo(
            board_name="tplink,archer-c6u-v1",
            target="ramips/mt7621",
            version="23.05.5",
            raw_json=b"{}",
        )
        with self.assertRaises(UpgradeError) as ctx:
            check_migration_guards(ramips_board, "24.10.0", guards)
        self.assertIn("https://example.invalid/dsa", str(ctx.exception))

        # Target below to_min (24.05 < 24.10) is allowed
        self.assertEqual(check_migration_guards(ramips_board, "24.05.0", guards), [])

        # Current above from_max (23.06 > 23.05) is allowed
        newer_ramips = BoardInfo(
            board_name="tplink,archer-c6u-v1",
            target="ramips/mt7621",
            version="23.06.0",
            raw_json=b"{}",
        )
        self.assertEqual(check_migration_guards(newer_ramips, "24.10.0", guards), [])

        # Warn without to_min fires only in emit_board_warnings; warn with to_min fires only in check_migration_guards
        custom_board = BoardInfo(
            board_name="vendor,router-a",
            target="ath79/generic",
            version="24.10.0",
            raw_json=b"{}",
        )
        early = emit_board_warnings(custom_board, guards)
        self.assertEqual(early, ["Always back up factory partition."])
        late = check_migration_guards(custom_board, "25.12.0", guards)
        self.assertEqual(len(late), 1)
        self.assertIn("Check flash layout.", late[0])

        # Config with builtin_migration_guards=True includes built-ins before custom rules
        cfg = Config(migration_guards=list(guards))
        self.assertEqual(
            cfg.effective_migration_guards(),
            [*BUILTIN_MIGRATION_GUARDS, *guards],
        )


class PackageTests(unittest.TestCase):
    def test_parse_opkg_and_explicit_roots(self) -> None:
        db = (
            "Package: dnsmasq-full\n"
            "Status: install user installed\n\n"
            "Package: libfoo\n"
            "Status: install user installed\n"
            "Auto-Installed: yes\n\n"
            "Package: removed-pkg\n"
            "Status: deinstall ok not-installed\n"
        )
        self.assertEqual(parse_installed_packages("opkg", db), {"dnsmasq-full", "libfoo"})
        self.assertEqual(parse_explicit_roots("opkg", db), {"dnsmasq-full"})

    def test_parse_apk_and_explicit_roots(self) -> None:
        db = "P:base-files\nV:1\n\nP:tailscale\nV:1.80\n"
        world = "base-files\ntailscale>=1.0\n"
        self.assertEqual(parse_installed_packages("apk", db), {"base-files", "tailscale"})
        self.assertEqual(parse_explicit_roots("apk", db, world), {"base-files", "tailscale"})

    def test_manifest_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            m = Path(tmp) / "custom-packages.txt"
            m.write_text("# comment\n-dnsmasq\ndnsmasq-full # inline\ntailscale\n", encoding="utf-8")
            adds, removes = validate_manifest(m)
            self.assertEqual(adds, {"dnsmasq-full", "tailscale"})
            self.assertEqual(removes, {"dnsmasq"})
            self.assertEqual(
                normalize_manifest_entries(m.read_text(encoding="utf-8")),
                {"-dnsmasq", "dnsmasq-full", "tailscale"},
            )

            m.write_text("dnsmasq\n-dnsmasq\n", encoding="utf-8")
            with self.assertRaises(UpgradeError):
                validate_manifest(m)

            m.write_text("bad package name\n", encoding="utf-8")
            with self.assertRaises(UpgradeError):
                validate_manifest(m)


class ArchiveAndFileTests(unittest.TestCase):
    def _make_tar_gz(self, path: Path, files: dict[str, bytes]) -> None:
        with tarfile.open(path, "w:gz") as tar:
            for name, content in files.items():
                info = tarfile.TarInfo(name=name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))

    def test_verify_sysupgrade_archive_ok_and_rejects_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            arc = Path(tmp) / "backup.tar.gz"
            base_files = {
                "etc/config/network": b"config interface lan\n",
                "etc/config/system": b"config system\n",
                "etc/custom-packages.txt": b"",
                "root/restore-packages.sh": b"#!/bin/sh\n",
                "root/.profile": b"export FOO=1\n",
            }
            self._make_tar_gz(arc, base_files)
            verify_sysupgrade_archive(
                arc,
                ["/etc/custom-packages.txt", "/root/restore-packages.sh"],
                ["/root/.profile"],
            )

            # Stale package DB must be rejected
            bad_files = {**base_files, "usr/lib/opkg/status": b"Package: foo\n"}
            self._make_tar_gz(arc, bad_files)
            with self.assertRaises(UpgradeError):
                verify_sysupgrade_archive(
                    arc,
                    ["/etc/custom-packages.txt", "/root/restore-packages.sh"],
                    ["/root/.profile"],
                )

    def test_append_lines_cleanly_and_write_checksums(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = root / "sample.txt"
            f.write_text("line1", encoding="utf-8")  # intentionally no trailing newline
            append_lines_cleanly(f, ["line2", "line3"])
            self.assertEqual(f.read_text(encoding="utf-8"), "line1\nline2\nline3\n")

            write_checksums(root)
            sums = (root / "SHA256SUMS").read_text(encoding="utf-8")
            self.assertEqual(sums, f"{sha256_file(f)}  sample.txt\n")


if __name__ == "__main__":
    unittest.main()
