# openwrt-upgrade

A safe, repeatable workstation tool for upgrading an OpenWrt router from a **stock, prebuilt `sysupgrade` image** and automatically restoring your extra packages afterward.

Why stock images instead of Attended Sysupgrade, which bundles your custom packages into the firmware? Attended Sysupgrade servers are often overloaded right after a new OpenWrt release. This tool uses official prebuilt images (verified by SHA-256), backs up your router off-device first, flashes with standard `sysupgrade`, verifies the reboot via kernel `boot_id`, and reinstalls your custom packages using a lightweight router-side BusyBox `sh` helper. It also ensures certain files are preserved and optionally lets you run a post-restore script after package restoration completes.

## Safety principles

- **Run on a trusted, direct LAN workstation** (macOS or Linux) — never on the router itself, and never over a VPN or Wi-Fi connection that depends on the router.
- **No `-F` (force), no `-n` (reset), no raw-flash writes, no wholesale package upgrades.**
- **Strict verification:** verifies SHA-256 locally and on the router, runs `sysupgrade -T`, inspects the generated `sysupgrade` backup archive to ensure required files are included and stale package databases (`opkg`/`apk` DBs, `overlay/`, Tailscale binaries) are *not* included.
- **Detached package restore:** runs `/root/restore-packages.sh` detached on the router so packages that restart networking, firewall, or Dropbear cannot kill the restore mid-flight, while streaming logs back to your workstation.
- **E8450 / RT3200 guard:** refuses to `sysupgrade` a Linksys E8450 / Belkin RT3200 from OpenWrt ≤ 23.x directly to ≥ 24.x (which requires the documented UBI installer migration).
- **Private backups:** creates `0700` recovery directories and reminds you that backups contain private SSH keys, passwords, and VPN state — store them on encrypted storage or securely delete after use.

## Requirements

- **Workstation:** macOS or Linux with:
  - Python 3.11+ (uses standard library only — no third-party dependencies)
  - OpenSSH (`ssh`) with key-based `root` login to the router and verified host key
  - `curl` (with HTTPS support)
- **Router:** OpenWrt with Dropbear/OpenSSH (`root` login on LAN), `ubus`, `sysupgrade`, and `apk` or `opkg`.

## Quick start

1. **Clone the repository:**
   ```bash
   git clone <repo-url> ~/git/openwrt-upgrade
   cd ~/git/openwrt-upgrade
   ```

2. **Create your local config** (`config.toml` is gitignored):
   ```bash
   cp config.toml.example config.toml
   ```
   Edit `config.toml` to set your router's direct LAN hostname/IP, backup directory, firmware download directory, and any extra router paths you want preserved in `/etc/sysupgrade.conf`.

3. **(Optional) Create a post-restore hook** (`post-restore` is gitignored):
   ```bash
   cp post-restore.example post-restore
   chmod +x post-restore
   ```
   Uncomment `post_restore = "./post-restore"` in `config.toml` and customize `./post-restore` for router-specific tweaks you want run after packages are reinstalled (e.g., `/etc/rc.local` settings or `tailscale up` flags).

4. **Test without flashing first:**
   ```bash
   ./openwrt-upgrade --prepare-only
   ```
   This runs SSH preflight, detects your board, downloads/verifies the image, takes off-router backups, lets you review/edit the package manifest, deploys the router-side restore helper, stages the image, and runs `sysupgrade -T` — without flashing.

## Usage

```bash
# Offer to download the official stable sysupgrade image for the detected board
./openwrt-upgrade

# Download a specific stable release
./openwrt-upgrade --version 25.12.7

# Use a manually downloaded local sysupgrade image (auto-checks official sha256sums)
./openwrt-upgrade path/to/openwrt-...-sysupgrade.itb

# Supply an explicit SHA-256 and override the router SSH host
./openwrt-upgrade --host root@192.168.1.1 --sha256 <64-hex-chars> firmware.bin

# Bootstrap, back up, and verify without flashing
./openwrt-upgrade --prepare-only

# Retry package restoration after an interrupted run or fixed feed/manifest
./openwrt-upgrade --restore-only

# Use an alternate config file
./openwrt-upgrade --config /path/to/other-router.toml

# Show all options
./openwrt-upgrade --help
```

### CLI options

| Option | Description |
| --- | --- |
| `--config PATH` | Path to TOML config file (default: `config.toml` in repo root if present) |
| `--host USER@HOST` | SSH destination (overrides `[router]` in config) |
| `--version VERSION` | Stable OpenWrt release to download (e.g. `25.12.7`) |
| `--sha256 HEX` | Expected 64-char SHA-256 for a local image |
| `--backup-dir DIR` | Off-router backup root directory |
| `--download-dir DIR` | Directory for caching downloaded firmware images |
| `--flash-backup` | Dump raw read-only MTD partitions without prompting |
| `--skip-flash-backup` | Skip raw MTD partition dumps without prompting |
| `--timeout SECONDS` | Seconds to wait for reboot/SSH after flashing |
| `--prepare-only` | Prepare, back up, and validate image without flashing |
| `--restore-only` | Run only `/root/restore-packages.sh` on the router |

## How it works

1. **Preflight:** Verifies `root` SSH access, OpenWrt release file, and `sysupgrade`.
2. **Board & firmware:** Queries `ubus call system board`, optionally downloads the exact official sysupgrade image from `downloads.openwrt.org`, and checks its SHA-256.
3. **Backup:** Creates a private `0700` timestamped backup directory containing:
   - Pre-bootstrap and ready-for-upgrade `sysupgrade -b` archives (validated with `tarfile`)
   - System, `/proc/mtd`, `ubinfo`, and repository snapshots
   - Optional read-only MTD flash dumps (`nanddump --bb=skipbad` for NAND when available, otherwise `dd`)
   - `SHA256SUMS` covering all artifacts in the recovery directory
4. **Bootstrap:**
   - Diffs live vs. `/rom` package databases (`apk` or `opkg`) to seed or update `/etc/custom-packages.txt`, and opens it in `$VISUAL`/`$EDITOR` if requested.
   - Detects Tailscale identity state (`/etc/tailscale/tailscaled.state` or UCI-configured path) and service enable/run policy, backing up the state file off-router without printing its contents.
   - Detects custom package feeds and non-ROM signing keys.
   - Installs/updates `/root/restore-packages.sh` (showing a unified diff if it changed) and appends preserved entries to `/etc/sysupgrade.conf`.
   - Verifies the resulting `sysupgrade -b` tarball contains all required files and no stale package DBs.
5. **Stage & flash:** Verifies `/tmp` free space (image + 8 MiB), transfers the image, re-verifies SHA-256 on the router, runs `sysupgrade -T`, prompts you to type `UPGRADE`, records `/proc/sys/kernel/random/boot_id`, and invokes `sysupgrade -k`.
6. **Reboot & restore:** Waits for SSH to return with a *new* `boot_id`, verifies board/target/release and preserved files, runs `/root/restore-packages.sh` detached while streaming its log, checks Tailscale health if applicable, and optionally runs your `post-restore` script.

## Package manifest (`/etc/custom-packages.txt`)

One package name per line; `#` comments are allowed:

```text
# Remove default firmware package before installing its full replacement
-dnsmasq
dnsmasq-full

# Additional packages to reinstall
ethtool
tailscale
```

- Removing a firmware package like `-dnsmasq` temporarily pins repository hostnames in `/etc/hosts` during the swap so package downloads don't break while DNS is down.
- If a replacement package fails to install, `restore-packages.sh` attempts to roll back the removed firmware package.
- If any package fails or is missing from the new release's repositories, fix `/etc/custom-packages.txt` or your feeds and rerun `./openwrt-upgrade --restore-only`.

## Repository layout

```text
.
├── openwrt-upgrade            # Executable CLI entrypoint (symlink-friendly)
├── openwrt_upgrade/           # Python 3 stdlib package
│   ├── cli.py                 # Argument parsing, cleanup, top-level workflow
│   ├── config.py              # TOML config loading & runtime context
│   ├── ssh.py                 # RouterSSH wrapper & atomic remote writes
│   ├── firmware.py            # Board detection, download, SHA-256, E8450 guard
│   ├── backup.py              # Config archive, system snapshots, MTD dumps
│   ├── packages.py            # apk/opkg inventory, manifest, Tailscale, feeds
│   ├── upgrade.py             # Deploy helpers, archive check, stage, flash, reboot
│   ├── restore.py             # Detached restore runner, log streaming, hook
│   └── ui.py                  # Terminal I/O, /dev/tty prompts, curl HTTPS fetch
├── router/
│   └── restore-packages.sh    # Standalone BusyBox/ash script deployed to router
├── config.toml.example        # Checked-in configuration template
├── post-restore.example       # Checked-in post-restore hook template
└── tests/
    └── test_openwrt_upgrade.py
```

## Running tests

```bash
python3 -m unittest discover -s tests -v
shellcheck router/restore-packages.sh post-restore.example
```

## Recovery notes

- Raw MTD dumps are read-only ECC-corrected data, **not** a guaranteed raw NAND+OOB recovery image. Never write them back blindly; consult your device's OpenWrt Table of Hardware page for rescue/TFTP recovery procedures.
- If a run fails after flashing starts, **do not flash again blindly**. Check the router over direct LAN/LuCI/SSH, and if it booted into the new release, run `./openwrt-upgrade --restore-only`.

## Acknowledgements

Authored: OpenAI GPT 6.2 Sol (High), Claude Opus 5.5 (Medium), Gemini Neon (High)
