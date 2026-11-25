#!/bin/bash
# LYRA OS uninstaller (also installed as /usr/local/lib/lyra/uninstall.sh).
#
#   sudo uninstall.sh                     remove LYRA code, units and configs; KEEP /var/lib/lyra
#   sudo uninstall.sh --purge             also delete /var/lib/lyra (music, database, IDENTITY),
#                                         /etc/lyra and the lyra user (asks for confirmation)
#   options: --restore-services  unmask/re-enable the services install.sh disabled
#            --yes               do not ask for confirmation
#
# Distro files replaced by LYRA (saved as <file>.lyra-orig) are restored.
# Packages are not removed (apt autoremove/purge them yourself if wanted).
set -euo pipefail

PURGE=0 RESTORE_SERVICES=0 YES=0
MANIFEST=/etc/lyra/installed-files
SERVICES=/usr/local/lib/lyra/services.txt

log()  { echo "[lyra-uninstall] $*"; }
warn() { echo "[lyra-uninstall] WARNING: $*" >&2; }
die()  { echo "[lyra-uninstall] ERROR: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --purge) PURGE=1 ;;
        --restore-services) RESTORE_SERVICES=1 ;;
        --yes|-y) YES=1 ;;
        -h|--help) sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
    shift
done
[ "$(id -u)" = 0 ] || die "run as root"

if [ "$PURGE" = 1 ] && [ "$YES" = 0 ]; then
    echo "This deletes ALL LYRA data: music, playlists, database and the device identity."
    echo "The device will have to be removed and claimed again in LYRA Web."
    read -r -p "Type 'delete' to continue: " answer
    [ "$answer" = "delete" ] || die "aborted"
fi

if [ -d /boot/firmware ]; then BOOT=/boot/firmware; else BOOT=/boot; fi

log "stopping and disabling LYRA services"
for u in lyra-screen.service lyra-net.service lyra-sync.service lyra-core.service lyra-backup.timer lyra-backup.service \
         lyra-firstboot.service lyra-wifi-import.service; do
    systemctl disable --now "$u" >/dev/null 2>&1 || true
done

# Services list must be read before /usr/local/lib/lyra is removed.
SERVICES_COPY=""
if [ -f "$SERVICES" ]; then SERVICES_COPY="$(cat "$SERVICES")"; fi

if [ -f "$MANIFEST" ]; then
    while read -r f; do
        [ -n "$f" ] || continue
        if [ "$f" = /etc/lyra/lyra.conf ] && [ "$PURGE" = 0 ]; then continue; fi
        if [ -f "$f.lyra-orig" ]; then
            mv -f "$f.lyra-orig" "$f"
            log "restored distro $f"
        else
            rm -f "$f"
        fi
    done < "$MANIFEST"
fi
rmdir /etc/systemd/system/mpd.service.d /etc/systemd/system/tmp.mount.d \
      /etc/systemd/system/bluealsa.service.d 2>/dev/null || true

# Boot configuration: drop managed blocks, re-enable KMS, remove LYRA kernel arguments.
if [ -f "$BOOT/config.txt" ]; then
    tmp="$(mktemp)"
    awk '/^# >>> LYRA:/ {skip=1; next} skip && /^# <<< LYRA:/ {skip=0; next} !skip {print}' "$BOOT/config.txt" > "$tmp"
    sed -i -E 's/^#lyra-disabled# //' "$tmp"
    cat "$tmp" > "$BOOT/config.txt"
    rm -f "$tmp"
    log "cleaned $BOOT/config.txt"
fi
if [ -f "$BOOT/cmdline.txt" ]; then
    line="$(head -n1 "$BOOT/cmdline.txt")"
    for tok in cgroup_enable=memory cgroup_memory=1; do
        line="$(printf '%s' " $line " | sed "s/ $tok / /g")"
    done
    printf '%s\n' "$(printf '%s' "$line" | sed -E 's/^ +//; s/ +$//')" > "$BOOT/cmdline.txt"
fi

rm -rf /opt/lyra /opt/lyra.prev /usr/local/lib/lyra /usr/local/bin/lyra

if [ "$RESTORE_SERVICES" = 1 ] && [ -n "$SERVICES_COPY" ]; then
    log "restoring services disabled by LYRA"
    while read -r action unit _; do
        case "$action" in mask|disable) ;; *) continue ;; esac
        systemctl unmask "$unit" >/dev/null 2>&1 || true
        systemctl enable "$unit" >/dev/null 2>&1 || true
    done <<< "$SERVICES_COPY"
    systemctl enable mpd.socket >/dev/null 2>&1 || true
fi

if [ "$PURGE" = 1 ]; then
    log "purging /var/lib/lyra, /etc/lyra and the lyra user"
    rm -rf /var/lib/lyra /etc/lyra
    if id lyra >/dev/null 2>&1; then
        if id mpd >/dev/null 2>&1; then gpasswd -d mpd lyra >/dev/null 2>&1 || true; fi
        userdel lyra 2>/dev/null || warn "could not delete user lyra"
    fi
    getent group lyra >/dev/null && groupdel lyra 2>/dev/null || true
    rm -rf /var/lib/lyra-screen /var/lib/lyra-net
    nmcli connection delete id lyra-hotspot >/dev/null 2>&1 || true
    if id lyra-net >/dev/null 2>&1; then userdel lyra-net 2>/dev/null || warn "could not delete user lyra-net"; fi
    getent group lyra-net >/dev/null && groupdel lyra-net 2>/dev/null || true
    if id lyra-screen >/dev/null 2>&1; then userdel lyra-screen 2>/dev/null || warn "could not delete user lyra-screen"; fi
    getent group lyra-screen >/dev/null && groupdel lyra-screen 2>/dev/null || true
else
    rm -f "$MANIFEST"
    log "kept /var/lib/lyra (music, database, identity) and /etc/lyra/lyra.conf"
fi

systemctl daemon-reload || true
sysctl -q --system >/dev/null 2>&1 || true
log "done. Reboot to apply the restored boot configuration."
