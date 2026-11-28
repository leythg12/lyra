#!/bin/bash
# Build the LYRA OS image with pi-gen (Raspberry Pi OS Lite 64-bit + stage-lyra).
#
#   ./build.sh                     Docker build (default), trixie
#   ./build.sh --native            native build (Debian/Ubuntu x86_64 with qemu-user-binfmt, or arm64)
#   LYRA_RELEASE=bookworm ./build.sh
#   ./build.sh --workdir /path     where pi-gen is checked out (default ~/lyra-build; NO spaces,
#                                  and on WSL2 it must be on the Linux filesystem, not /mnt/c)
#   ./build.sh --continue          resume a failed Docker build (CONTINUE=1, PRESERVE_CONTAINER=1)
#   ./build.sh --prepare-only      clone pi-gen and stage the sources, do not build
#
# Output: <workdir>/pi-gen/deploy/<date>-lyra-os.img.xz plus .sha256 (and pi-gen's .info).
set -euo pipefail

# ---- pinned pi-gen ------------------------------------------------------------------------------
# 64-bit images come from pi-gen's arm64 line (branch `arm64` for trixie, `bookworm-arm64` for
# bookworm); we pin a release TAG *and* verify its commit. UPDATE THESE PINS when Raspberry Pi
# publishes a new release: `git ls-remote https://github.com/RPi-Distro/pi-gen 'refs/tags/*arm64'`
PIGEN_URL="https://github.com/RPi-Distro/pi-gen.git"
PIGEN_TAG_TRIXIE="2026-10-06-raspios-trixie-arm64"
PIGEN_COMMIT_TRIXIE="b2cd98a9ee08a31ef7d0110ed09f2492bbd972ec"
PIGEN_TAG_BOOKWORM="2026-10-06-raspios-bookworm-arm64"
PIGEN_COMMIT_BOOKWORM="47e27df5bd5d12d824764e6e6da2b619ba8e2501"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
WORKDIR="${LYRA_BUILD_DIR:-$HOME/lyra-build}"
MODE=docker CONTINUE=0 PREPARE_ONLY=0
RELEASE="${LYRA_RELEASE:-trixie}"

log() { echo "[lyra-build] $*"; }
die() { echo "[lyra-build] ERROR: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --native) MODE=native ;;
        --docker) MODE=docker ;;
        --workdir) WORKDIR="$2"; shift ;;
        --release) RELEASE="$2"; shift ;;
        --continue) CONTINUE=1 ;;
        --prepare-only) PREPARE_ONLY=1 ;;
        -h|--help) sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
    shift
done

case "$RELEASE" in
    trixie) TAG="$PIGEN_TAG_TRIXIE"; COMMIT="$PIGEN_COMMIT_TRIXIE" ;;
    bookworm) TAG="$PIGEN_TAG_BOOKWORM"; COMMIT="$PIGEN_COMMIT_BOOKWORM" ;;
    *) die "unsupported release '$RELEASE' (trixie | bookworm)" ;;
esac
case "$WORKDIR" in *" "*) die "work directory must not contain spaces (debootstrap limitation): $WORKDIR" ;; esac
case "$WORKDIR" in /mnt/[a-z]/*) die "on WSL2 build on the Linux filesystem (e.g. ~/lyra-build), not $WORKDIR" ;; esac
[ "$(uname -s)" = Linux ] || die "pi-gen needs Linux (use WSL2 on Windows, see README.md)"

PIGEN="$WORKDIR/pi-gen"
mkdir -p "$WORKDIR"

# ---- 0. validate audio config with the real Debian alsa-lib / mpd (Docker; skipped without it) ---
log "checking audio + network configuration against debian:$RELEASE"
bash "$HERE/check-os-config.sh" "$RELEASE" || die "OS configuration check failed (see above)"

# ---- 1. pi-gen checkout at the pinned commit ----------------------------------------------------
if [ -d "$PIGEN/.git" ]; then
    current="$(git -C "$PIGEN" rev-parse HEAD)"
    if [ "$current" != "$COMMIT" ]; then
        log "switching pi-gen to $TAG"
        git -C "$PIGEN" fetch --depth 1 origin "refs/tags/$TAG:refs/tags/$TAG"
        git -C "$PIGEN" checkout -q --force "$TAG"
    fi
else
    log "cloning pi-gen $TAG"
    git clone -q --depth 1 --branch "$TAG" "$PIGEN_URL" "$PIGEN"
fi
actual="$(git -C "$PIGEN" rev-parse HEAD)"
[ "$actual" = "$COMMIT" ] || die "pi-gen tag $TAG resolves to $actual, expected $COMMIT (tag moved? update the pin deliberately)"
log "pi-gen at $TAG ($actual)"

# ---- 2. stage-lyra + LYRA sources ---------------------------------------------------------------
rm -rf "$PIGEN/stage-lyra"
cp -r "$HERE/stage-lyra" "$PIGEN/stage-lyra"
SRC_STAGE="$PIGEN/stage-lyra/01-lyra/files/lyra-src"
rm -rf "$SRC_STAGE"
mkdir -p "$SRC_STAGE"
(cd "$REPO" && tar --exclude='__pycache__' --exclude='*.pyc' --exclude='pi/tests' \
    -cf - pi/lyra pi/os pi/scripts deployment/installation docs/OS.md docs/FIRST_BOOT.md docs/SCREEN.md docs/NETWORK.md docs/UPDATES.md docs/VIDEO.md) \
    | (cd "$SRC_STAGE" && tar -xf -)
# Git on Windows/exFAT may not keep the executable bit; pi-gen silently SKIPS non-executable
# NN-run.sh / prerun.sh, so set it explicitly. Also normalise CRLF line endings.
find "$PIGEN/stage-lyra" -type f \( -name '*.sh' -o -name 'EXPORT_IMAGE' -o -name '*-packages*' \) \
    -exec sed -i 's/\r$//' {} +
find "$SRC_STAGE" -type f \( -name '*.sh' -o -path '*/pi/scripts/*' -o -path '*/pi/os/*' \) \
    -exec sed -i 's/\r$//' {} +
chmod +x "$PIGEN/stage-lyra/prerun.sh" "$PIGEN/stage-lyra"/*/[0-9][0-9]-run.sh
# Only the LYRA image is exported (not an extra plain "lite" image from stage2).
touch "$PIGEN/stage2/SKIP_IMAGES"

# ---- 3. resolved config (Docker sources it inside the container, without our environment) -------
(
    export LYRA_RELEASE="$RELEASE"
    export LYRA_IMAGE_VERSION="$(tr -d ' \r\n' < "$HERE/VERSION")"
    # shellcheck source=config
    . "$HERE/config"
    for v in IMG_NAME PI_GEN_RELEASE RELEASE STAGE_LIST TARGET_HOSTNAME FIRST_USER_NAME \
             DISABLE_FIRST_BOOT_USER_RENAME ENABLE_SSH PUBKEY_SSH_FIRST_USER PUBKEY_ONLY_SSH \
             ENABLE_CLOUD_INIT LOCALE_DEFAULT KEYBOARD_KEYMAP KEYBOARD_LAYOUT TIMEZONE_DEFAULT \
             WPA_COUNTRY DEPLOY_COMPRESSION COMPRESSION_LEVEL; do
        if [ -n "${!v+x}" ]; then printf '%s=%q\n' "$v" "${!v}"; fi
    done
) > "$PIGEN/config"
log "pi-gen config:"; sed 's/^/    /' "$PIGEN/config"

if [ "$PREPARE_ONLY" = 1 ]; then log "prepared in $PIGEN (--prepare-only)"; exit 0; fi

# ---- 4. build -------------------------------------------------------------------------------------
start=$(date +%s)
cd "$PIGEN"
if [ "$MODE" = docker ]; then
    command -v docker >/dev/null || die "docker not found (or use --native)"
    docker info >/dev/null 2>&1 || die "the Docker daemon is not running"
    if [ "$CONTINUE" = 1 ]; then
        CONTINUE=1 PRESERVE_CONTAINER=1 ./build-docker.sh
    else
        ./build-docker.sh
    fi
else
    [ "$(id -u)" = 0 ] || die "native builds must run as root: sudo $0 --native"
    ./build.sh
fi
log "build took $(( ($(date +%s) - start) / 60 )) min"

# ---- 5. checksums ---------------------------------------------------------------------------------
cd "$PIGEN/deploy"
shopt -s nullglob
images=( *lyra-os*.img.xz *lyra-os*.img *lyra-os*.zip )
[ ${#images[@]} -gt 0 ] || die "no image found in $PIGEN/deploy"
for img in "${images[@]}"; do
    sha256sum "$img" > "$img.sha256"
    log "image: $PIGEN/deploy/$img"
    log "sha256: $(cut -d' ' -f1 "$img.sha256")"
done
