#!/bin/bash
# LYRA OS installer for Raspberry Pi OS Lite 64-bit (trixie; bookworm supported).
#
#   sudo ./deployment/installation/install.sh            # on a Pi, from a repo checkout
#   install.sh --image --src /var/tmp/lyra-src           # inside the pi-gen chroot (image build)
#   install.sh --update --src <dir>                      # used by update.sh
#   install.sh --activate --src /opt/lyra/releases/<v>   # used by lyra-update (OTA): system files only
#
# Idempotent: safe to run again at any time. Never touches the contents of /var/lib/lyra
# (music, database, device identity) beyond creating missing directories.
#
# Options:
#   --src DIR          repository root (default: two levels above this script)
#   --image            image-build mode: no service start/stop, no firstboot (every flashed
#                      card must create its OWN identity), no runtime sysctl/hostnamectl
#   --update           keep hostname, do not start services (update.sh restarts them)
#   --no-apt           do not install/purge packages
#   --no-start         do not start services at the end
#   --hostname NAME    hostname to set (default: lyra)
#   --keep-hostname    leave the hostname alone
#   --keep-kms         keep dtoverlay=vc4-kms-v3d enabled in config.txt
#   --no-screen        do not enable the 3.5" SPI touchscreen (no piscreen overlay, lyra-screen disabled)
#   --force            continue on an unsupported architecture / OS release
#   --activate         OTA: install units/configs/polkit/udev/boot settings from a release dir
#                      (layout lyra/ os/ scripts/ installation/); no apt, no code copy, no starts
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cd "$SCRIPT_DIR/../.." && pwd)"
IMAGE=0 UPDATE=0 NO_APT=0 NO_START=0 FORCE=0 KEEP_KMS=0 NO_SCREEN=0 ACTIVATE=0
HOSTNAME_WANTED="lyra" KEEP_HOSTNAME=0
LYRA_USER=lyra
SCREEN_USER=lyra-screen
NET_USER=lyra-net
PREFIX=/opt/lyra
LIBDIR=/usr/local/lib/lyra
STATE=/var/lib/lyra
MANIFEST=/etc/lyra/installed-files
REBOOT_NEEDED=0

log()  { echo "[lyra-install] $*"; }
warn() { echo "[lyra-install] WARNING: $*" >&2; }
die()  { echo "[lyra-install] ERROR: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --src) SRC="$(cd "$2" && pwd)"; shift ;;
        --image) IMAGE=1; NO_START=1 ;;
        --update) UPDATE=1; NO_START=1; KEEP_HOSTNAME=1 ;;
        --no-apt) NO_APT=1 ;;
        --no-start) NO_START=1 ;;
        --hostname) HOSTNAME_WANTED="$2"; shift ;;
        --keep-hostname) KEEP_HOSTNAME=1 ;;
        --keep-kms) KEEP_KMS=1 ;;
        --no-screen) NO_SCREEN=1 ;;
        --activate) ACTIVATE=1; NO_APT=1; NO_START=1; KEEP_HOSTNAME=1; UPDATE=1 ;;
        --force) FORCE=1 ;;
        -h|--help) sed -n '2,29p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
    shift
done

[ "$(id -u)" = 0 ] || die "run as root (sudo $0)"
# --no-screen is remembered so update.sh (install.sh --update) keeps the touchscreen off.
if [ "$UPDATE" = 1 ] && [ -f /etc/lyra/no-screen ]; then NO_SCREEN=1; fi
if [ "$ACTIVATE" = 1 ]; then
    [ -f "$SRC/lyra/__init__.py" ] && [ -d "$SRC/os" ] || die "not a LYRA release directory: $SRC"
else
    [ -f "$SRC/pi/lyra/__init__.py" ] || die "LYRA sources not found in $SRC (use --src)"
fi

# resolve <repo-relative path>: real path in a repo checkout, or in a release dir (--activate)
resolve() {
    local p="$1"
    if [ "$ACTIVATE" = 1 ]; then
        case "$p" in
            pi/os/*) p="os/${p#pi/os/}" ;;
            pi/scripts/*) p="scripts/${p#pi/scripts/}" ;;
            pi/lyra/*) p="lyra/${p#pi/lyra/}" ;;
            deployment/installation/*) p="installation/${p#deployment/installation/}" ;;
        esac
    fi
    printf '%s/%s' "$SRC" "$p"
}

# ---- platform checks ---------------------------------------------------------------------------
check_platform() {
    local arch
    arch="$(dpkg --print-architecture 2>/dev/null || uname -m)"
    case "$arch" in
        arm64|aarch64) ;;
        *) [ "$FORCE" = 1 ] && warn "architecture $arch is not arm64" || die "architecture $arch is not arm64 (Raspberry Pi OS Lite 64-bit required; --force to override)" ;;
    esac
    # shellcheck disable=SC1091
    . /etc/os-release
    case "${VERSION_CODENAME:-}" in
        trixie|bookworm) log "OS: ${PRETTY_NAME:-$VERSION_CODENAME} ($arch)" ;;
        *) [ "$FORCE" = 1 ] && warn "untested OS release '${VERSION_CODENAME:-?}'" || die "unsupported OS release '${VERSION_CODENAME:-?}' (trixie or bookworm expected; --force to override)" ;;
    esac
    CODENAME="${VERSION_CODENAME:-unknown}"
}

if [ -d /boot/firmware ]; then BOOT=/boot/firmware; else BOOT=/boot; fi

# ---- helpers -----------------------------------------------------------------------------------
record() { mkdir -p "$(dirname "$MANIFEST")"; echo "$1" >> "$MANIFEST"; }

# install_file <path relative to repo> <destination> <mode>   (source MUST exist)
install_file() {
    local src dest="$2" mode="$3"
    src="$(resolve "$1")"
    [ -f "$src" ] || die "missing source file $1"
    mkdir -p "$(dirname "$dest")"
    if [ -f "$dest" ] && [ ! -f "$dest.lyra-orig" ] && ! grep -qxF "$dest" "$MANIFEST" 2>/dev/null; then
        cp -a "$dest" "$dest.lyra-orig"   # keep the distro version for uninstall.sh
    fi
    install -m "$mode" -o root -g root "$src" "$dest"
    record "$dest"
}

# install_optional <path relative to repo> <destination> <mode>   (missing source = warning)
install_optional() {
    if [ -f "$(resolve "$1")" ]; then install_file "$@"; else warn "optional file $1 not found - skipped"; fi
}

# install_config <path relative to repo> <destination>   (never overwrites local edits)
install_config() {
    local src dest="$2"
    src="$(resolve "$1")"
    [ -f "$src" ] || die "missing source file $1"
    mkdir -p "$(dirname "$dest")"
    if [ -f "$dest" ]; then
        if ! cmp -s "$src" "$dest"; then
            install -m 0644 "$src" "$dest.dist"
            log "kept existing $dest (new defaults in $dest.dist)"
        fi
    else
        install -m 0644 "$src" "$dest"
    fi
    record "$dest"
}

unit_exists() {
    local u="$1" d
    for d in /etc/systemd/system /usr/lib/systemd/system /lib/systemd/system; do
        [ -e "$d/$u" ] && return 0
    done
    return 1
}

sysd() { systemctl "$@" >/dev/null 2>&1 || warn "systemctl $* failed"; }

# set_block <file> <name> <snippet...>: replace the "# >>> LYRA:<name>" block with the snippets.
set_block() {
    local file="$1" name="$2"; shift 2
    local begin="# >>> LYRA:$name >>> (managed by LYRA install.sh, do not edit inside)"
    local end="# <<< LYRA:$name <<<"
    [ -f "$file" ] || { warn "$file not found - $name block skipped"; return 0; }
    local tmp; tmp="$(mktemp)"
    awk -v b="# >>> LYRA:$name >>>" -v e="$end" '
        index($0, b) == 1 { skip = 1; next }
        skip && $0 == e   { skip = 0; next }
        !skip             { print }' "$file" > "$tmp"
    {
        echo "$begin"
        local s
        for s in "$@"; do cat "$s"; echo; done
        echo "$end"
    } >> "$tmp"
    if ! cmp -s "$tmp" "$file"; then
        cat "$tmp" > "$file"
        REBOOT_NEEDED=1
        log "updated LYRA:$name block in $file"
    fi
    rm -f "$tmp"
}

# ---- steps -------------------------------------------------------------------------------------
apt_packages() {
    if [ "$NO_APT" = 1 ]; then log "skipping apt (--no-apt)"; return 0; fi
    local pkgs extra="" p
    pkgs="$(sed -e 's/#.*//' "$(resolve deployment/installation/packages.txt)" | tr -s '[:space:]' ' ')"
    if ! dpkg -s rpi-swap >/dev/null 2>&1; then extra="$extra systemd-zram-generator"; fi
    export DEBIAN_FRONTEND=noninteractive
    log "apt: installing $pkgs $extra"
    apt-get update -qq
    # shellcheck disable=SC2086
    apt-get install -y -q --no-install-recommends $pkgs $extra
    if dpkg -s dphys-swapfile >/dev/null 2>&1; then
        log "apt: replacing dphys-swapfile (SD-card swap file) with zram"
        # Not purged (a Raspberry Pi OS meta package may depend on it): the swap file is removed
        # and the service is masked via services.txt.
        if [ "$IMAGE" = 0 ]; then
            dphys-swapfile swapoff 2>/dev/null || true
            dphys-swapfile uninstall 2>/dev/null || true
        fi
    fi
    for p in pulseaudio pipewire pipewire-pulse wireplumber; do
        if dpkg -s "$p" >/dev/null 2>&1; then
            warn "$p is installed: it competes with bluez-alsa for A2DP - remove it (apt purge $p)"
        fi
    done
}

create_user() {
    if ! getent group "$LYRA_USER" >/dev/null; then groupadd --system "$LYRA_USER"; fi
    if ! id "$LYRA_USER" >/dev/null 2>&1; then
        useradd --system --gid "$LYRA_USER" --home-dir "$STATE" --no-create-home \
            --shell /usr/sbin/nologin --comment "LYRA music services" "$LYRA_USER"
        log "created system user $LYRA_USER"
    fi
    local g
    for g in audio bluetooth; do
        getent group "$g" >/dev/null || groupadd --system "$g"
        usermod -a -G "$g" "$LYRA_USER"
    done
    # MPD reads the music library (group lyra, dirs 0750 / files 0640) but never the device dir.
    if id mpd >/dev/null 2>&1; then usermod -a -G "$LYRA_USER" mpd; fi
    # Touchscreen UI: own unprivileged user; framebuffer (video) + touch input (input) only. It
    # reaches lyra-core over loopback HTTP and NetworkManager via polkit - no access to the
    # music library, the database or the device credentials.
    if ! getent group "$SCREEN_USER" >/dev/null; then groupadd --system "$SCREEN_USER"; fi
    if ! id "$SCREEN_USER" >/dev/null 2>&1; then
        useradd --system --gid "$SCREEN_USER" --home-dir /var/lib/lyra-screen --no-create-home \
            --shell /usr/sbin/nologin --comment "LYRA touchscreen UI" "$SCREEN_USER"
        log "created system user $SCREEN_USER"
    fi
    for g in video input; do
        getent group "$g" >/dev/null || groupadd --system "$g"
        usermod -a -G "$g" "$SCREEN_USER"
    done
    # Network owner (lyra-net): the only user with NetworkManager rights (50-lyra-network.rules).
    # lyra-core (user lyra) joins group lyra-net to reach /run/lyra-net/control.sock (0660).
    if ! getent group "$NET_USER" >/dev/null; then groupadd --system "$NET_USER"; fi
    if ! id "$NET_USER" >/dev/null 2>&1; then
        useradd --system --gid "$NET_USER" --home-dir /var/lib/lyra-net --no-create-home \
            --shell /usr/sbin/nologin --comment "LYRA network manager" "$NET_USER"
        log "created system user $NET_USER"
    fi
    usermod -a -G "$NET_USER" "$LYRA_USER"
}

state_dirs() {
    install -d -o "$LYRA_USER" -g "$LYRA_USER" -m 0750 "$STATE"
    local d
    for d in artwork playlists cache logs; do
        install -d -o "$LYRA_USER" -g "$LYRA_USER" -m 0750 "$STATE/$d"
    done
    # Music: group audio + setgid so mpd (group audio) can read every file lyra-sync writes
    # (pi/os/audio/INSTALL.md). mpd also joins group lyra to traverse /var/lib/lyra (0750).
    for d in music music/cloud music/local; do
        install -d -o "$LYRA_USER" -g audio -m 2775 "$STATE/$d"
    done
    if id mpd >/dev/null 2>&1; then
        install -d -o mpd -g audio /var/lib/mpd /var/lib/mpd/playlists
    fi
    for d in device database backups; do
        install -d -o "$LYRA_USER" -g "$LYRA_USER" -m 0700 "$STATE/$d"
    done
    # Secrets must stay private even if an older version left looser modes behind.
    find "$STATE/device" -maxdepth 1 -type f -exec chmod 0600 {} + 2>/dev/null || true
}

install_code() {
    # v0.4 layout (OTA): /opt/lyra/releases/<version>/{lyra,os,scripts,installation} and the
    # atomic symlink /opt/lyra/current; every unit uses PYTHONPATH=/opt/lyra/current.
    PYTHONPATH="$SRC/pi" python3 -m lyra.update.layout install-source --src "$SRC" --root "$PREFIX" \
        || die "could not install the release tree"
    local version
    version="$(readlink "$PREFIX/current" | sed 's#.*/##')"
    [ -n "$version" ] || die "$PREFIX/current missing after install-source"
    # v0.3 installed the package directly as /opt/lyra/lyra: drop it, units no longer use it.
    if [ -d "$PREFIX/lyra" ] && [ ! -L "$PREFIX/lyra" ]; then rm -rf "$PREFIX/lyra"; fi
    local rev=""
    if command -v git >/dev/null 2>&1 && [ -e "$SRC/.git" ]; then
        rev="$(git -C "$SRC" rev-parse --short HEAD 2>/dev/null || true)"
    fi
    echo "${version}${rev:+ ($rev)}" > "$PREFIX/VERSION"
    mkdir -p "$PREFIX/docs"
    local doc
    for doc in OS.md FIRST_BOOT.md SCREEN.md NETWORK.md UPDATES.md VIDEO.md; do
        [ -f "$SRC/docs/$doc" ] && install -m 0644 "$SRC/docs/$doc" "$PREFIX/docs/$doc"
    done
    log "installed LYRA $version to $PREFIX/releases/$version (current)"
}

install_scripts() {
    install_file pi/scripts/lyra /usr/local/bin/lyra 0755
    install_file pi/scripts/lyra-wifi /usr/local/bin/lyra-wifi 0755
    install_file pi/scripts/lyra-wifi-import "$LIBDIR/lyra-wifi-import" 0755
    install_file deployment/installation/update.sh "$LIBDIR/update.sh" 0755
    install_file deployment/installation/uninstall.sh "$LIBDIR/uninstall.sh" 0755
    install_file pi/os/system/services.txt "$LIBDIR/services.txt" 0644
}

install_units() {
    local u
    for u in lyra-firstboot.service lyra-core.service lyra-sync.service lyra-backup.service \
             lyra-backup.timer lyra-wifi-import.service lyra-screen.service lyra-net.service \
             lyra-splash.service lyra-apply@.service lyra-netplan-import.service; do
        install_file "pi/os/systemd/$u" "/etc/systemd/system/$u" 0644
    done
    # Units of the OTA updater and the video player (present from v0.4.0 on).
    for u in lyra-update.service lyra-update-rollback.service lyra-update-check.service lyra-update-check.timer \
             lyra-update-usb@.service lyra-video.service; do
        install_optional "pi/os/systemd/$u" "/etc/systemd/system/$u" 0644
    done
    install_file pi/os/systemd/mpd.service.d/lyra.conf /etc/systemd/system/mpd.service.d/lyra.conf 0644
    install_file pi/os/systemd/tmp.mount.d/lyra.conf /etc/systemd/system/tmp.mount.d/lyra.conf 0644
}

install_configs() {
    install_config pi/os/lyra/lyra.conf /etc/lyra/lyra.conf
    install_file pi/os/avahi/lyra-http.service /etc/avahi/services/lyra-http.service 0644
    install_file pi/os/network/NetworkManager-lyra.conf /etc/NetworkManager/conf.d/90-lyra.conf 0644
    # Captive portal DNS for the hotspot only (NetworkManager's shared-mode dnsmasq).
    install_file pi/os/network/dnsmasq-shared-lyra.conf /etc/NetworkManager/dnsmasq-shared.d/lyra-captive.conf 0644
    install_file pi/os/system/journald-lyra.conf /etc/systemd/journald.conf.d/90-lyra.conf 0644
    install_file pi/os/system/sysctl-lyra.conf /etc/sysctl.d/90-lyra.conf 0644
    install_file pi/os/system/tmpfiles-lyra.conf /etc/tmpfiles.d/lyra.conf 0644
    if dpkg -s rpi-swap >/dev/null 2>&1; then
        install_file pi/os/system/rpi-swap-lyra.conf /etc/rpi/swap.conf.d/80-lyra.conf 0644
    else
        install_file pi/os/system/zram-generator.conf /etc/systemd/zram-generator.conf 0644
    fi
    if [ -d /etc/polkit-1/rules.d ] || [ -d /usr/share/polkit-1 ]; then
        install_file pi/os/polkit/50-lyra.rules /etc/polkit-1/rules.d/50-lyra.rules 0644
        install_file pi/os/polkit/50-lyra-network.rules /etc/polkit-1/rules.d/50-lyra-network.rules 0644
    else
        warn "polkit not installed - the touchscreen cannot manage Wi-Fi or reboot (apt install polkitd)"
    fi
    install_file pi/os/dbus/lyra-bluetooth.conf /etc/dbus-1/system.d/lyra-bluetooth.conf 0644
    # Touch panel: stable /dev/lyra-panel + early splash/lyra-screen start (field bug 7).
    install_file pi/os/udev/90-lyra-panel.rules /etc/udev/rules.d/90-lyra-panel.rules 0644
    # HDMI login prompt shows Wi-Fi / hotspot info written by lyra-net (field bug 6).
    mkdir -p /etc/issue.d
    ln -sfn /run/lyra-net/issue /etc/issue.d/lyra.issue
    record /etc/issue.d/lyra.issue
    install_splash
    install_update_files
    mkdir -p /var/log/journal   # Storage=persistent
}

# OTA updater (lyra-update) + Debian security updates. Public release keys only (never a private
# key); keys added by a signed key rotation (rotated-*.pub) are never removed here.
install_update_files() {
    local k d unit n=0
    install -d -m 0755 -o root -g root /etc/lyra/update-keys
    for k in "$(resolve pi/os/update/keys)"/*.pub; do
        [ -f "$k" ] || continue
        install -m 0644 -o root -g root "$k" "/etc/lyra/update-keys/$(basename "$k")"
        record "/etc/lyra/update-keys/$(basename "$k")"
        n=$((n + 1))
    done
    [ "$n" -gt 0 ] || warn "no release public key in pi/os/update/keys - this device will refuse every update (run deployment/keygen.sh)"
    install_file pi/os/update/apt/52lyra-unattended-upgrades /etc/apt/apt.conf.d/52lyra-unattended-upgrades 0644
    install_file pi/os/update/apt/20auto-upgrades /etc/apt/apt.conf.d/20auto-upgrades 0644
    for d in "$(resolve pi/os/update/systemd)"/*.d; do
        [ -d "$d" ] || continue
        unit="$(basename "$d")"
        install_file "pi/os/update/systemd/$unit/lyra.conf" "/etc/systemd/system/$unit/lyra.conf" 0644
    done
    install_file pi/os/update/90-lyra-update-usb.rules /etc/udev/rules.d/90-lyra-update-usb.rules 0644
    install -d -o "$LYRA_USER" -g "$LYRA_USER" -m 0750 "$STATE/updates-incoming"
}

# Boot splash: pre-rendered panel image for lyra-splash.service + Plymouth theme for HDMI.
install_splash() {
    local pkgroot
    if [ "$ACTIVATE" = 1 ]; then pkgroot="$SRC"; else pkgroot="$PREFIX/current"; fi
    mkdir -p /usr/share/lyra /usr/share/plymouth/themes/lyra
    if env PYTHONPATH="$pkgroot" SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy PYGAME_HIDE_SUPPORT_PROMPT=1 \
            python3 -m lyra.screen --render-splash /usr/share/lyra/splash-panel.rgb565 >/dev/null 2>&1 &&
       env PYTHONPATH="$pkgroot" SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy PYGAME_HIDE_SUPPORT_PROMPT=1 \
            python3 -m lyra.screen --render-splash /usr/share/plymouth/themes/lyra/logo.png >/dev/null 2>&1; then
        record /usr/share/lyra/splash-panel.rgb565
        record /usr/share/plymouth/themes/lyra/logo.png
    else
        warn "could not render the boot splash (python3-pygame missing?) - boot shows no logo"
    fi
    install_file pi/os/plymouth/lyra/lyra.plymouth /usr/share/plymouth/themes/lyra/lyra.plymouth 0644
    install_file pi/os/plymouth/lyra/lyra.script /usr/share/plymouth/themes/lyra/lyra.script 0644
    if command -v plymouth-set-default-theme >/dev/null 2>&1; then
        plymouth-set-default-theme lyra >/dev/null 2>&1 || warn "could not select the LYRA Plymouth theme"
        if [ "$IMAGE" = 0 ] && ls "$BOOT"/initramfs* >/dev/null 2>&1 && command -v update-initramfs >/dev/null; then
            update-initramfs -u >/dev/null 2>&1 || warn "update-initramfs failed (Plymouth theme applies from the root fs)"
        fi
    fi
}

# Audio / Bluetooth files, exactly as listed in pi/os/audio/INSTALL.md (owner: Agent 4).
install_audio() {
    install_file pi/os/mpd/mpd.conf /etc/mpd.conf 0644
    install_file pi/os/audio/asound.conf /etc/asound.conf 0644
    install_file pi/os/audio/main.conf /etc/bluetooth/main.conf 0644
    install_file pi/os/audio/bluealsa-lyra.sh "$LIBDIR/bluealsa-lyra" 0755
    install_file pi/os/audio/systemd/bluealsa.service.d/lyra.conf /etc/systemd/system/bluealsa.service.d/lyra.conf 0644
    AUDIO_SNIPPETS=("$(resolve pi/os/audio/config-txt-audio.snippet)")
    [ -f "${AUDIO_SNIPPETS[0]}" ] || die "missing source file pi/os/audio/config-txt-audio.snippet"
}

boot_config() {
    local cfg="$BOOT/config.txt" cmd="$BOOT/cmdline.txt"
    if [ -f "$cfg" ]; then
        set_block "$cfg" system "$(resolve pi/os/system/config-txt-lyra.snippet)"
        if [ ${#AUDIO_SNIPPETS[@]} -gt 0 ]; then set_block "$cfg" audio "${AUDIO_SNIPPETS[@]}"; fi
        if [ "$NO_SCREEN" = 0 ]; then
            set_block "$cfg" screen "$(resolve pi/os/screen/config-txt-screen.snippet)"
        else
            set_block "$cfg" screen   # empty block: removes a previously installed screen overlay
        fi
        if [ "$KEEP_KMS" = 0 ] && grep -qE '^dtoverlay=vc4-kms-v3d' "$cfg"; then
            sed -i -E 's/^(dtoverlay=vc4-kms-v3d.*)$/#lyra-disabled# \1/' "$cfg"
            REBOOT_NEEDED=1
            log "disabled the KMS GPU driver in $cfg (headless; --keep-kms to keep it)"
        fi
    else
        warn "$cfg not found - boot configuration skipped"
    fi
    if [ -f "$cmd" ]; then
        local line tok changed=0 quiet_file
        line="$(head -n1 "$cmd")"
        quiet_file="$(resolve pi/os/system/cmdline-quiet.txt)"
        # "Verbose boot" (Settings > System) keeps the full boot log: skip the quiet tokens.
        if grep -qs '"verbose": *true' "$STATE/system-requests/boot-verbose.json"; then quiet_file=/dev/null; fi
        while read -r tok; do
            case "$tok" in ''|'#'*) continue ;; esac
            case " $line " in *" $tok "*) ;; *) line="$line $tok"; changed=1 ;; esac
        done < <(cat "$(resolve pi/os/system/cmdline-additions.txt)" "$quiet_file" 2>/dev/null)
        if [ "$changed" = 1 ]; then
            printf '%s\n' "$line" > "$cmd"
            REBOOT_NEEDED=1
            log "updated kernel command line in $cmd"
        fi
    fi
    if [ -d "$BOOT" ]; then
        install -m 0644 "$(resolve pi/os/boot/lyra-wifi.txt.example)" "$BOOT/lyra-wifi.txt.example"
        record "$BOOT/lyra-wifi.txt.example"
    fi
}

set_hostname() {
    if [ "$KEEP_HOSTNAME" = 1 ]; then return 0; fi
    [[ "$HOSTNAME_WANTED" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] || die "invalid hostname '$HOSTNAME_WANTED'"
    local current; current="$(cat /etc/hostname 2>/dev/null || true)"
    if [ "$current" != "$HOSTNAME_WANTED" ]; then
        echo "$HOSTNAME_WANTED" > /etc/hostname
        if [ "$IMAGE" = 0 ]; then hostname "$HOSTNAME_WANTED" 2>/dev/null || true; fi
        log "hostname set to $HOSTNAME_WANTED (http://$HOSTNAME_WANTED.local)"
    fi
    if grep -qE '^127\.0\.1\.1' /etc/hosts; then
        sed -i -E "s/^127\.0\.1\.1.*/127.0.1.1\t$HOSTNAME_WANTED/" /etc/hosts
    else
        printf '127.0.1.1\t%s\n' "$HOSTNAME_WANTED" >> /etc/hosts
    fi
}

configure_services() {
    [ "$IMAGE" = 1 ] || systemctl daemon-reload
    local u
    # mpd.service has Also=mpd.socket and enabling it fails while the socket is masked, so
    # unmask here; services.txt disables + masks mpd.socket again right below.
    if unit_exists mpd.socket; then sysd unmask mpd.socket; fi
    for u in mpd.service bluetooth.service avahi-daemon.service NetworkManager.service              bluealsa.service bluealsad.service; do
        if unit_exists "$u"; then sysd enable "$u"; fi
    done
    # /tmp on tmpfs (bookworm ships tmp.mount outside the unit path).
    if ! unit_exists tmp.mount && [ -f /usr/share/systemd/tmp.mount ]; then
        cp /usr/share/systemd/tmp.mount /etc/systemd/system/tmp.mount
        record /etc/systemd/system/tmp.mount
    fi
    if [ -f /etc/systemd/system/tmp.mount ]; then sysd enable tmp.mount; fi

    local action unit
    while read -r action unit _; do
        case "$action" in ''|'#'*) continue ;; esac
        unit_exists "$unit" || continue
        case "$action" in
            mask)
                [ "$IMAGE" = 1 ] || systemctl stop "$unit" >/dev/null 2>&1 || true
                sysd disable "$unit"
                sysd mask "$unit" ;;
            disable)
                [ "$IMAGE" = 1 ] || systemctl stop "$unit" >/dev/null 2>&1 || true
                sysd disable "$unit" ;;
            *) warn "services.txt: unknown action '$action'" ;;
        esac
    done < "$(resolve pi/os/system/services.txt)"

    for u in lyra-firstboot.service lyra-wifi-import.service lyra-netplan-import.service \
             lyra-apply@wifi-country.service lyra-net.service lyra-core.service lyra-sync.service lyra-backup.timer; do
        sysd enable "$u"
    done
    for u in lyra-update.service lyra-update-check.timer lyra-video.service apt-daily.timer apt-daily-upgrade.timer; do
        if unit_exists "$u"; then sysd enable "$u"; fi
    done
    if [ "$NO_SCREEN" = 0 ]; then sysd enable lyra-screen.service; else sysd disable lyra-screen.service; fi
    if [ "$IMAGE" = 0 ]; then
        systemctl daemon-reload
        sysctl -q --system >/dev/null 2>&1 || warn "sysctl --system failed"
        systemd-tmpfiles --create /etc/tmpfiles.d/lyra.conf >/dev/null 2>&1 || true
        systemctl restart systemd-journald >/dev/null 2>&1 || true
        systemctl reload-or-restart avahi-daemon >/dev/null 2>&1 || true
        systemctl reload NetworkManager >/dev/null 2>&1 || true
        systemctl reload dbus >/dev/null 2>&1 || true          # lyra-bluetooth.conf
        udevadm control --reload >/dev/null 2>&1 || true        # 90-lyra-panel.rules
    fi
}

start_services() {
    if [ "$NO_START" = 1 ]; then return 0; fi
    log "starting services"
    local u
    for u in bluetooth.service bluealsa.service mpd.service; do
        if unit_exists "$u"; then
            systemctl restart "$u" || warn "$u failed to start (see: journalctl -u $u)"
        fi
    done
    systemctl start lyra-firstboot.service || warn "lyra-firstboot failed (see: journalctl -u lyra-firstboot)"
    systemctl restart lyra-net.service || warn "lyra-net failed to start (see: lyra logs net)"
    systemctl restart lyra-core.service || warn "lyra-core failed to start (see: lyra logs core)"
    systemctl restart lyra-sync.service || warn "lyra-sync failed to start (see: lyra logs sync)"
    if [ "$NO_SCREEN" = 0 ]; then
        # Without the panel (or before the first reboot that loads the overlay) it exits cleanly.
        systemctl restart lyra-screen.service || warn "lyra-screen failed to start (see: lyra logs screen)"
    fi
    systemctl start lyra-backup.timer || true
    echo
    /usr/local/bin/lyra id || warn "device identity not available yet"
}

image_safety_check() {
    # A device identity baked into an image would be shared by every card flashed from it.
    local f
    for f in device/identity.json device/credentials.json device/firstboot.done database/lyra.db; do
        [ ! -e "$STATE/$f" ] || die "image mode: $STATE/$f exists - refusing to build an image with a device identity/database"
    done
    # Hotspot credentials are generated on each device's first boot - never baked into an image.
    for f in /var/lib/lyra-net/hotspot.json /var/lib/lyra-net/state.json \
             /etc/NetworkManager/system-connections/lyra-hotspot.nmconnection \
             /var/lib/lyra-update/state.json; do
        [ ! -e "$f" ] || die "image mode: $f exists - refusing to build an image with hotspot credentials"
    done
}

activate_main() {
    # OTA (lyra-update, as root): system files of the release in $SRC. Idempotent; the updater
    # restarts the services and runs the health check afterwards.
    check_platform
    log "activating release $SRC"
    if [ -f "$MANIFEST" ]; then sort -u "$MANIFEST" -o "$MANIFEST"; fi
    create_user
    state_dirs
    install_scripts
    install_units
    install_configs
    install_audio
    boot_config
    configure_services
    systemctl daemon-reload || warn "daemon-reload failed"
    sort -u "$MANIFEST" -o "$MANIFEST"
    udevadm control --reload >/dev/null 2>&1 || true
    log "release activated$([ "$REBOOT_NEEDED" = 1 ] && echo ' (boot configuration changed: reboot to apply)')"
}

main() {
    if [ "$ACTIVATE" = 1 ]; then activate_main; return; fi
    check_platform
    if [ "$IMAGE" = 1 ]; then image_safety_check; fi
    log "installing LYRA from $SRC (image=$IMAGE update=$UPDATE boot=$BOOT)"
    if [ -f "$MANIFEST" ]; then sort -u "$MANIFEST" -o "$MANIFEST"; fi
    apt_packages
    create_user
    state_dirs
    install_code
    install_scripts
    install_units
    install_configs
    install_audio
    boot_config
    set_hostname
    configure_services
    if [ "$NO_SCREEN" = 1 ]; then mkdir -p /etc/lyra; touch /etc/lyra/no-screen; else rm -f /etc/lyra/no-screen; fi
    sort -u "$MANIFEST" -o "$MANIFEST"
    if [ "$IMAGE" = 1 ]; then image_safety_check; fi
    start_services
    log "done."
    if [ "$REBOOT_NEEDED" = 1 ] && [ "$IMAGE" = 0 ]; then
        log "boot configuration changed (config.txt/cmdline.txt): reboot to apply (sudo reboot)"
    fi
}

main
