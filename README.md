# openwrt-upgrade

A safe, repeatable workstation tool for upgrading an OpenWrt router from a **stock, prebuilt `sysupgrade` image** (or a local custom SquashFS image) and automatically restoring your extra packages afterward.

OpenWrt already ships first-party upgrade tools — including [Attended Sysupgrade](https://openwrt.org/docs/guide-user/installation/attended.sysupgrade) (`luci-app-attendedsysupgrade` and `owut`), the [Firmware Selector](https://firmware-selector.openwrt.org/), manual [LuCI](https://openwrt.org/docs/guide-quick-start/sysupgrade.luci) / [CLI](https://openwrt.org/docs/guide-user/installation/sysupgrade.cli) `sysupgrade`**, and the local [Image Builder](https://openwrt.org/docs/guide-user/additional-software/imagebuilder). This tool automates the workstation-driven safety workflow around `sysupgrade`: it verifies firmware by SHA-256, captures and inspects off-router backups before touching flash, flashes with standard `sysupgrade`, confirms reboot via kernel `boot_id`, restores extra packages via a detached BusyBox `sh` helper (including from custom feeds), and optionally runs a local `post-restore` hook.

Bonus: this is a useful alternative for upgrading to the latest OpenWrt release when the official Attended Sysupgrade servers are too overloaded to build you a custom SquashFS image on demand.

## Should you use this tool?

The biggest architectural difference between `openwrt-upgrade` (with a stock image) and Attended Sysupgrade (ASU) is **where your extra packages live**:
- **Attended Sysupgrade (`luci-app-attendedsysupgrade` / `owut`)** builds a custom SquashFS image on `sysupgrade.openwrt.org` with your packages compressed into read-only `/rom`, but those build servers are frequently overloaded (*"too many in the queue"*) right after a new OpenWrt release, and neither tool automatically saves an off-router backup.
- **`openwrt-upgrade` with a stock image** uses CDN-backed official binaries from `downloads.openwrt.org` (never queued), backs up and verifies your router off-device first, and reinstalls your extra packages into writable `/overlay` after reboot.

### Pick your path by router flash size

1. **Tight flash (e.g., 8 MB or cramped 16 MB flash, ~1–4 MB free `/overlay`):**
   **Don't use the stock-image + `/overlay` path.** Extra packages often won't fit uncompressed/less-compressed in `/overlay` (and replacing a default package like `dnsmasq` with `dnsmasq-full` leaves the original occupying read-only `/rom`). Running a JFFS2 `/overlay` nearly full can also break `uci commit` or future upgrades. Wait for ASU to clear, or build a custom SquashFS image locally with **Image Builder** *(you can still flash that local custom image through `openwrt-upgrade` — see below)*.
2. **Middle-ground flash (e.g., 16–32 MB flash, enough `/overlay` for your packages with some room left):**
   **Consider a two-phase upgrade.**
   - **Phase 1 (release day):** Upgrade immediately with `openwrt-upgrade` using the stock official image so you get security/bug fixes without waiting on overloaded ASU servers, even if `/overlay` ends up fairly full for a few days.
   - **Phase 2 (later, optional):** Once ASU / Firmware Selector is free — or whenever you want more `/overlay` headroom to install additional packages — reflash the same release using a custom SquashFS image to compress your packages into `/rom` and reclaim `/overlay`.
3. **Ample flash (e.g., 128 MB+ NAND, eMMC, x86 — such as E8450/RT3200, Flint 2, RPi, mini-PCs):**
   **Use `openwrt-upgrade` directly with no need for a second flash.** With tens of megabytes to gigabytes of free `/overlay`, keeping extra packages in `/overlay` has no practical downside — unless you specifically want faster single-stage reboots or need non-stock packages just to bring WAN online.

### Best of all worlds (for tight & middle-ground flash): custom SquashFS + `openwrt-upgrade`

This option is only a real benefit for **tight-flash** and **middle-ground flash** routers where saving `/overlay` space actually matters — on **ample-flash** routers, it adds an extra image-building step for no meaningful space gain (just let `openwrt-upgrade` download and flash the stock image directly).

If you need a compressed SquashFS image *without* giving up `openwrt-upgrade`'s off-router backups, archive validation, MTD dumps, `boot_id` verification, custom-feed support, or `post-restore` hook, wait until the ASU servers backing [Firmware Selector](https://firmware-selector.openwrt.org/) are not overloaded (or use **Local Image Builder** on day 1), build/download your custom SquashFS `sysupgrade` image with your official packages baked in, and flash it *through* `openwrt-upgrade`:

```bash
./openwrt-upgrade --sha256 <image-sha256> path/to/custom-sysupgrade.bin
```

Because `/root/restore-packages.sh` skips any package already present in the image, your baked-in packages stay compressed in `/rom` (minimal `/overlay` usage), any remaining custom-feed packages still get restored, and your `post-restore` hook still runs. This is also the cleanest way to run **Phase 2** of the two-phase workflow above.

*(If you instead run Phase 2 via LuCI Attended Sysupgrade or `owut`, everything `openwrt-upgrade` added to `/etc/sysupgrade.conf` — such as `/root/.profile`, SSH keys, and Tailscale state — will still be preserved automatically, though public ASU will omit custom-feed packages, automated off-router backups, and your local `post-restore` hook.)*

## How this compares to official OpenWrt upgrade methods

See OpenWrt's official upgrade guides for full details on built-in methods: [generic sysupgrade overview](https://openwrt.org/docs/guide-user/installation/generic.sysupgrade), [CLI sysupgrade](https://openwrt.org/docs/guide-user/installation/sysupgrade.cli), and [LuCI sysupgrade](https://openwrt.org/docs/guide-quick-start/sysupgrade.luci).

| Method | Image source | Extra packages | Off-router backup & preflight | Depends on ASU server? | Needs WAN after reboot? | Flash space efficiency |
| --- | --- | --- | --- | --- | --- | --- |
| **LuCI Attended Sysupgrade** (`luci-app-attendedsysupgrade`) | Custom SquashFS built on ASU server | Baked into `/rom` automatically | Manual (separate LuCI download) | Yes | No | High (SquashFS-compressed) |
| **CLI Attended Sysupgrade** (`owut`, legacy `auc`) | Custom SquashFS built on ASU server | Baked into `/rom` automatically | Manual (`sysupgrade -b` + `scp`) | Yes | No | High (SquashFS-compressed) |
| **Firmware Selector + Manual Flash** (`firmware-selector.openwrt.org`) | Stock prebuilt *or* custom ASU build | Baked in (if customized) or manual | Manual | Only if customized | Only if stock | High (if customized) / Lower (if stock) |
| **Manual Stock Sysupgrade** (LuCI or SSH `sysupgrade`) | Stock prebuilt (`downloads.openwrt.org`) | Manual reinstall (or `opkg-extras`) | Manual | No | Yes (to reinstall) | Lower (`/overlay` installs) |
| **Local Image Builder** (`make image` + manual flash) | Custom SquashFS built locally on Linux | Baked into `/rom` (incl. local pkgs) | Manual | No | No | High (SquashFS-compressed) |
| **`openwrt-upgrade`** (this tool) | Stock prebuilt (`downloads.openwrt.org`) *or* local custom SquashFS | Auto-reinstalled into `/overlay` (skips any already in image) | **Automated** (validated archives, optional MTD dumps, `--prepare-only`) | No | Yes (for package index / restore) | Lower with stock / **High** with local custom image |

### When to choose each method

- **LuCI Attended Sysupgrade or `owut` (default choice for most users):** Best if your packages are all from official OpenWrt repos, the ASU servers aren't overloaded, and you want a one-step router-side upgrade with minimal setup. Remember to download a manual off-router config backup first.
- **Firmware Selector + LuCI/CLI:** Best if you want a pre-built custom image (optionally with a `uci-defaults` first-boot script) to archive locally, or if you need a clean-slate (`-n`) upgrade without keeping old settings, again assuming the ASU servers aren't overloaded.
- **Manual LuCI / CLI `sysupgrade`:** Best for near-stock routers with few or no extra packages and zero extra tooling.
- **Local Image Builder:** Best for tight-flash routers on release day (no ASU queue), offline/fleet builds, or baking custom files and local packages directly into SquashFS.
- **`openwrt-upgrade`:** Best if you want **automated off-router backups and archive verification**, **stock prebuilt images without ASU queues**, **custom feeds/keys**, **safe firmware package swaps** (`-dnsmasq` → `dnsmasq-full`), **`boot_id` reboot verification**, and a **local `post-restore` hook** — or if you want all of those safety rails when flashing a local custom SquashFS image.

### Trade-offs of `openwrt-upgrade`

- **More `/overlay` space used (with stock images):** Reinstalled packages live in `/overlay`, and removing a default package (like `dnsmasq`) does not free its space in read-only `/rom`. See the flash-size tiers and custom SquashFS option above.
- **Requires working WAN + DNS after reboot:** If your internet uplink depends on a non-stock package (e.g., USB tethering/cellular drivers, WireGuard/Tailscale-only routing, or extra NIC firmware), flashing a stock image first will block package restoration — use a custom SquashFS image instead.
- **Two-stage upgrade window (with stock images):** The router reboots into stock firmware first, then installs packages one by one (which takes longer and can briefly restart DNS, firewall, or VPN services) rather than booting straight into the final state.
- **More workstation setup:** Requires Python 3.11+, key-based `root` SSH access over direct LAN, and a `config.toml` — overkill if you just want a quick click in LuCI.
- **Preserves settings only (no `-n` clean flash):** Intentionally refuses `-n`/`-F`; for clean-slate major-version rebuilds or device migrations that require fresh config, use manual `sysupgrade -n` or Image Builder.

## Safety principles

- **Run on a trusted, direct LAN workstation** (macOS or Linux) — never on the router itself, and never over a VPN or Wi-Fi connection that depends on the router.
- **No `-F` (force), no `-n` (reset), no raw-flash writes, no wholesale package upgrades.**
- **Strict verification:** verifies SHA-256 locally and on the router, runs `sysupgrade -T`, inspects the generated `sysupgrade` backup archive to ensure required files are included and stale package databases (`opkg`/`apk` DBs, `overlay/`, Tailscale binaries) are *not* included.
- **Detached package restore:** runs `/root/restore-packages.sh` detached on the router so packages that restart networking, firewall, or Dropbear cannot kill the restore mid-flight, while streaming logs back to your workstation.
- **Configurable migration guards:** ships with a built-in guard for Linksys E8450 / Belkin RT3200 (refusing `sysupgrade` from OpenWrt ≤ 23.x directly to ≥ 24.x, which requires the documented UBI installer migration) and lets you define your own board/target warnings or version-crossing blocks via `[[migration_guards]]` in `config.toml` (or disable built-ins with `builtin_migration_guards = false`).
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
│   ├── firmware.py            # Board detection, download, SHA-256, migration guards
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
