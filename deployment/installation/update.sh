#!/bin/bash
# LYRA OS update (installed as /usr/local/lib/lyra/update.sh, run via `sudo lyra update ...`).
#
#   update.sh <dir>                    a LYRA repository checkout / extracted release
#   update.sh <file.tar.gz|.tar.xz>    a release tarball
#   update.sh <https://...tar.gz>      download a release tarball (HTTPS only)
#   options: --sha256 HEX   verify the tarball   --no-backup   --no-restart
#
# Preserves /var/lib/lyra (music, database, device identity and secret) and /etc/lyra/lyra.conf.
# Developer/git path (signed OTA bundles go through lyra-update, docs/UPDATES.md).
# Takes a database backup first, keeps the previous release (/opt/lyra/releases/<v>) and rolls back
# automatically if lyra-core does not come up within 60 s.
set -euo pipefail
# The whole script is one function: bash parses it completely before running it, so
# install.sh replacing /usr/local/lib/lyra/update.sh mid-update cannot corrupt this run.
SELF="${BASH_SOURCE[0]}"
main() {

    PREFIX=/opt/lyra
    SOURCE="" SHA256="" BACKUP=1 RESTART=1

    log()  { echo "[lyra-update] $*"; }
    warn() { echo "[lyra-update] WARNING: $*" >&2; }
    die()  { echo "[lyra-update] ERROR: $*" >&2; exit 1; }

    while [ $# -gt 0 ]; do
        case "$1" in
            --sha256) SHA256="$(printf '%s' "$2" | tr '[:upper:]' '[:lower:]')"; shift ;;
            --no-backup) BACKUP=0 ;;
            --no-restart) RESTART=0 ;;
            -h|--help) sed -n '2,13p' "$SELF" | sed 's/^# \{0,1\}//'; exit 0 ;;
            -*) die "unknown option: $1" ;;
            *) SOURCE="$1" ;;
        esac
        shift
    done

    [ "$(id -u)" = 0 ] || die "run as root (sudo lyra update ...)"
    [ -n "$SOURCE" ] || die "usage: lyra update <dir | release.tar.gz | https://.../release.tar.gz> [--sha256 HEX]"

    # Large temporary files live on disk, not on the /tmp tmpfs.
    WORK="$(mktemp -d /var/tmp/lyra-update.XXXXXX)"
    cleanup() { rm -rf "$WORK"; }
    trap cleanup EXIT

    fetch_source() {
        local tarball=""
        case "$SOURCE" in
            https://*)
                log "downloading $SOURCE"
                tarball="$WORK/release.tar"
                curl -fL --proto '=https' --retry 3 --connect-timeout 15 -o "$tarball" "$SOURCE"
                ;;
            http://*) die "refusing plain HTTP; use an https:// URL or a local file" ;;
            *)
                if [ -d "$SOURCE" ]; then
                    SRC="$(cd "$SOURCE" && pwd)"
                    return 0
                fi
                [ -f "$SOURCE" ] || die "no such file or directory: $SOURCE"
                tarball="$SOURCE"
                ;;
        esac
        if [ -n "$SHA256" ]; then
            local actual
            actual="$(sha256sum "$tarball" | awk '{print $1}')"
            [ "$actual" = "$SHA256" ] || die "SHA-256 mismatch (expected $SHA256, got $actual)"
            log "SHA-256 verified"
        else
            warn "no --sha256 given; tarball integrity not verified"
        fi
        mkdir -p "$WORK/src"
        tar -xf "$tarball" -C "$WORK/src" --no-same-owner
        local found
        found="$(find "$WORK/src" -maxdepth 4 -path '*/deployment/installation/install.sh' -print -quit)"
        [ -n "$found" ] || die "the release does not contain deployment/installation/install.sh"
        SRC="$(cd "$(dirname "$found")/../.." && pwd)"
    }

    wait_active() {
        local unit="$1" i
        for i in $(seq 1 60); do
            if systemctl is-active --quiet "$unit"; then return 0; fi
            if systemctl is-failed --quiet "$unit"; then return 1; fi
            sleep 1
        done
        return 1
    }

    rollback() {
        warn "lyra-core did not start - rolling the code back to the previous version"
        if [ -n "${OLD_CURRENT:-}" ] && [ -d "$OLD_CURRENT" ]; then
            # atomic: new symlink next to it, then rename over /opt/lyra/current
            ln -sfn "$OLD_CURRENT" "$PREFIX/current.rollback"
            mv -Tf "$PREFIX/current.rollback" "$PREFIX/current"
            echo "$(basename "$OLD_CURRENT") (rolled back)" > "$PREFIX/VERSION"
            if [ -f "$OLD_CURRENT/installation/install.sh" ]; then
                bash "$OLD_CURRENT/installation/install.sh" --activate --src "$OLD_CURRENT" || warn "re-activating the old release failed"
            fi
            systemctl daemon-reload
            systemctl restart lyra-core.service lyra-sync.service || true
            systemctl try-restart lyra-screen.service || true
        fi
        die "update failed; previous version restored (see: lyra logs core)"
    }

    SRC=""
    fetch_source
    [ -f "$SRC/deployment/installation/install.sh" ] || die "install.sh not found in $SRC"
    log "updating from $SRC ($(sed -n 's/^VERSION *= *"\(.*\)"/\1/p' "$SRC/pi/lyra/config.py" 2>/dev/null || echo '?'))"
    log "current version: $(cat "$PREFIX/VERSION" 2>/dev/null || echo none)"

    if [ "$BACKUP" = 1 ] && [ -f /var/lib/lyra/database/lyra.db ]; then
        log "backing up the database"
        runuser -u lyra -- env PYTHONPATH="$PREFIX/current:$PREFIX" PYTHONDONTWRITEBYTECODE=1 \
            python3 -m lyra.tools.backup create || warn "backup failed (continuing)"
    fi

    # The release layout keeps the previous release on disk; remember which one was current.
    OLD_CURRENT="$(readlink -f "$PREFIX/current" 2>/dev/null || true)"
    rm -rf "$PREFIX.prev"            # v0.3 leftover

    bash "$SRC/deployment/installation/install.sh" --update --src "$SRC"

    if [ "$RESTART" = 1 ]; then
        systemctl daemon-reload
        log "restarting lyra-core and lyra-sync"
        systemctl restart lyra-net.service || true
        systemctl restart lyra-core.service || true
        wait_active lyra-core.service || rollback
        systemctl restart lyra-sync.service || warn "lyra-sync failed to restart (see: lyra logs sync)"
        systemctl try-restart lyra-screen.service || true
    fi
    log "LYRA is now at $(cat "$PREFIX/VERSION")"
}

main "$@"
