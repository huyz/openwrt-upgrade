"""Unit tests for openwrt_upgrade (stdlib only, no live router required)."""

from __future__ import annotations

import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from openwrt_upgrade.backup import write_checksums
from openwrt_upgrade.config import Config, load_config_file
from openwrt_upgrade.firmware import (
    check_e8450_migration_guard,
    parse_board_json,
    parse_sha256sums,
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

    def test_e8450_migration_guard(self) -> None:
        with self.assertRaises(UpgradeError):
            check_e8450_migration_guard("linksys,e8450-ubi", "23.05.5", "24.10.0")
        # 24.x -> 25.x is allowed
        check_e8450_migration_guard("linksys,e8450-ubi", "24.10.0", "25.12.0")
        # 23.x -> 23.x is allowed
        check_e8450_migration_guard("linksys,e8450-ubi", "23.05.4", "23.05.5")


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
