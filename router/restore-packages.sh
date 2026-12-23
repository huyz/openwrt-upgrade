#!/bin/sh
# Installed by openwrt-upgrade. BusyBox/ash compatible, rerunnable.
# Reads /etc/custom-packages.txt: one package per line; "-name" removes a
# firmware package first (e.g. -dnsmasq before dnsmasq-full). Packages are
# installed one at a time, so one unavailable package does not block the rest.
# Exits 1 if anything could not be done; fix the cause and run it again.
set -eu
set -f
manifest=/etc/custom-packages.txt
marker='# restore-packages'
test -f "$manifest"
set --
removes=
while IFS= read -r line || [ -n "$line" ]; do
    p=$(printf '%s\n' "${line%%#*}" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
    [ -n "$p" ] || continue
    name=${p#-}
    case "$name" in
        ''|[!A-Za-z0-9]*|*[!A-Za-z0-9+_.-]*) echo "Invalid package: $p" >&2; exit 1 ;;
    esac
    if [ "$name" != "$p" ]; then removes="$removes $name"; else set -- "$@" "$name"; fi
done < "$manifest"

if command -v apk >/dev/null 2>&1; then pm=apk
elif command -v opkg >/dev/null 2>&1; then pm=opkg
else echo "No supported package manager" >&2; exit 1
fi
pm_update() { if [ "$pm" = apk ]; then apk update; else opkg update; fi; }
pm_add() { if [ "$pm" = apk ]; then apk add "$1"; else opkg install "$1"; fi; }
pm_del() { if [ "$pm" = apk ]; then apk del "$1"; else opkg remove "$1"; fi; }
# Dry run: fails on conflicts as well as on unknown packages.
pm_can_add() { if [ "$pm" = apk ]; then apk add --simulate "$1"; else opkg install --noaction "$1"; fi; }
is_installed() {
    if [ "$pm" = apk ]; then
        grep -Fqx "P:$1" /lib/apk/db/installed
    else
        opkg status "$1" 2>/dev/null | grep -q '^Status:.* installed$'
    fi
}
# True if the package or a provider satisfying its virtual name is installed.
is_present() {
    if [ "$pm" = apk ]; then
        apk info -e "$1" >/dev/null 2>&1
    else
        is_installed "$1" || awk -v p="$1" '
            /^Package:/ { pkg = $2 }
            /^Provides:/ { for (i = 2; i <= NF; i++) { sub(/,$/, "", $i); if ($i == p) prov = 1 } }
            /^Status:.* installed$/ { inst = 1 }
            /^$/ { if (inst && (pkg == p || prov)) { found = 1; exit 0 }; pkg = ""; prov = 0; inst = 0 }
            END { if (inst && (pkg == p || prov)) found = 1; exit (found ? 0 : 1) }
        ' /usr/lib/opkg/status 2>/dev/null
    fi
}
pm_pkg_meta() {
    if [ "$pm" = apk ]; then apk info -a "$1" 2>/dev/null || :
    else opkg info "$1" 2>/dev/null || :
    fi
}
is_replacement_for() {
    if [ "$pm" = apk ]; then
        pm_pkg_meta "$1" | awk -v r="$2" '
            / (replaces|provides|breaks|conflicts):$/ { sec = 1; next }
            /^$/ { sec = 0; next }
            sec {
                gsub(/[,:!~<>=()]/, " ")
                for (i = 1; i <= NF; i++) if ($i == r) { found = 1; exit 0 }
            }
            END { exit (found ? 0 : 1) }
        '
    else
        pm_pkg_meta "$1" | awk -v r="$2" '
            /^(Conflicts|Replaces|Provides):/ {
                sub(/^[^:]*:/, "")
                gsub(/[,:!~<>=()]/, " ")
                for (i = 1; i <= NF; i++) if ($i == r) { found = 1; exit 0 }
            }
            END { exit (found ? 0 : 1) }
        '
    fi
}
# True only if the repositories lack the package (not merely a conflict).
not_in_repos() {
    out=$(pm_can_add "$1" 2>&1) || :
    case "$out" in *"no such package"*|*"Unknown package"*) return 0 ;; esac
    return 1
}
retry() {
    max=$1; shift
    n=0
    until "$@"; do
        n=$((n + 1))
        [ "$n" -lt "$max" ] || return 1
        sleep 10
    done
}
# Removing a DNS server package (dnsmasq) leaves the router unable to resolve
# the repository hosts it then needs. Pin them in /etc/hosts meanwhile.
pin_repo_hosts() {
    set +f
    hosts=$(cat /etc/apk/repositories /etc/apk/repositories.d/* /etc/opkg/distfeeds.conf /etc/opkg/customfeeds.conf 2>/dev/null |
        sed -n '/^[[:space:]]*#/d; s#.*://\([^/@]*@\)\{0,1\}\([A-Za-z0-9.-][A-Za-z0-9.-]*\).*#\2#p' | sort -u)
    set -f
    if [ -n "$hosts" ] && [ -s /etc/hosts ] && [ -n "$(tail -c 1 /etc/hosts)" ]; then
        echo >> /etc/hosts
    fi
    for h in $hosts; do
        nslookup "$h" 2>/dev/null | awk -v h="$h" -v m="$marker" '
            /^Name:/ { n = 1; next }
            n && /^Address/ {
                for (i = 2; i <= NF; i++)
                    if ($i ~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/ || $i ~ /^[0-9a-fA-F]*:[0-9a-fA-F:]*:[0-9a-fA-F]*$/)
                        print $i " " h " " m
            }' >> /etc/hosts || :
    done
}
unpin_repo_hosts() { sed -i "/ $marker\$/d" /etc/hosts 2>/dev/null || :; }
trap unpin_repo_hosts EXIT
trap 'exit 1' INT TERM

missing=''; failed=''; failed_adds=''; skipped=''; removed=''
retry 8 pm_update || { echo "Package index update failed" >&2; exit 1; }
for p in "$@"; do
    if not_in_repos "$p"; then missing="$missing $p"; fi
done
[ -z "$missing" ] ||
    echo "Not in the configured repositories (renamed, dropped, or from a missing custom feed?):$missing" >&2

if [ -n "$removes" ]; then
    if [ -n "$missing" ]; then
        # The unavailable packages may be the replacements; do not strand the router.
        echo "Skipping firmware package removals because some packages are unavailable:$removes" >&2
        skipped=$removes
    else
        unpin_repo_hosts
        pin_repo_hosts
        for r in $removes; do
            is_installed "$r" || continue
            echo "Removing firmware package $r"
            if pm_del "$r"; then removed="$removed $r"; else failed="$failed -$r"; fi
        done
    fi
fi

for p in "$@"; do
    case " $missing " in *" $p "*) continue ;; esac
    if is_present "$p"; then continue; fi
    echo "Installing $p"
    if retry 3 pm_add "$p" && is_present "$p"; then :; else
        failed="$failed $p"
        failed_adds="$failed_adds $p"
    fi
done

# Put back removed firmware packages whose declared replacement failed to install.
# Intentionally removed packages unrelated to failed installs are left removed.
if [ -n "$removed" ] && [ -n "$failed_adds" ]; then
    for r in $removed; do
        need_rollback=0
        for f in $failed_adds; do
            if is_replacement_for "$f" "$r"; then
                need_rollback=1
                break
            fi
        done
        if [ "$need_rollback" = 1 ] && pm_can_add "$r" >/dev/null 2>&1; then
            echo "Reinstalling firmware package $r" >&2
            pm_add "$r" || echo "Could not reinstall $r" >&2
        fi
    done
fi
unpin_repo_hosts

# Restore the pre-upgrade enable/run policy, not an unconditional tailscale up.
if [ -f /etc/custom-packages.tailscale-policy ] && [ -x /etc/init.d/tailscale ]; then
    enabled=$(sed -n '1p' /etc/custom-packages.tailscale-policy)
    running=$(sed -n '2p' /etc/custom-packages.tailscale-policy)
    if [ "$enabled" = yes ]; then /etc/init.d/tailscale enable
    else /etc/init.d/tailscale disable; fi
    if [ "$running" = yes ]; then
        /etc/init.d/tailscale restart || failed="$failed tailscale(start)"
    else
        /etc/init.d/tailscale stop || :
    fi
fi

if [ -n "$missing$failed$skipped" ]; then
    echo "Package restoration INCOMPLETE." >&2
    [ -z "$missing" ] || echo "  Not in repositories:$missing" >&2
    [ -z "$failed" ] || echo "  Failed:$failed" >&2
    [ -z "$skipped" ] || echo "  Removals skipped:$skipped" >&2
    echo "Fix $manifest or the package sources, then run this again." >&2
    exit 1
fi
echo "Package restoration complete."
