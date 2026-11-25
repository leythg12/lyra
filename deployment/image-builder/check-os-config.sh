#!/bin/bash
# Validate LYRA's audio + network config files with the REAL Debian packages before an image is built:
#   * /etc/asound.conf is parsed by alsa-lib (aplay -L). A config error there disables ALSA
#     for every program, MPD included - that is how image v0.2 lost the 3.5 mm jack.
#   * /etc/mpd.conf is loaded by mpd (config errors abort start-up).
# Runs inside a throw-away debian:<release> container (Docker) or, with --inside, in the
# current Debian system (used by the container itself). No sound card is needed: missing-card
# errors are expected and ignored; configuration errors fail the check.
#
#   deployment/image-builder/check-os-config.sh [trixie|bookworm]
set -euo pipefail
RELEASE="${1:-trixie}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"

if [ "${1:-}" != "--inside" ]; then
    command -v docker >/dev/null || { echo "check-os-config: docker not found - skipped" >&2; exit 0; }
    docker info >/dev/null 2>&1 || { echo "check-os-config: Docker daemon not running - skipped" >&2; exit 0; }
    exec docker run --rm -e VERBOSE="${VERBOSE:-0}" -v "$REPO/pi/os:/lyra-os:ro" -v "$HERE/check-os-config.sh:/check.sh:ro" \
        "debian:$RELEASE" bash /check.sh --inside
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null
apt-get install -y -qq --no-install-recommends alsa-utils bluez-alsa-utils mpd dnsmasq-base >/dev/null 2>&1
fail=0

sed 's/\r$//' /lyra-os/audio/asound.conf > /etc/asound.conf
out="$(aplay -L 2>&1 || true)"
if grep -qE 'ALSA lib conf\.c|may be old or corrupted|hooks failed' <<<"$out"; then
    echo "FAIL asound.conf is rejected by alsa-lib:"; grep 'ALSA lib' <<<"$out" | sed 's/^/    /'; fail=1
else
    for pcm in default lyra_analog lyra_bluetooth; do
        grep -qx "$pcm" <<<"$out" || { echo "FAIL asound.conf: PCM '$pcm' not defined"; fail=1; }
    done
    # Opening must get as far as looking up the card (no card exists in a container).
    open="$(aplay -D default -d 1 -q /dev/zero 2>&1 || true)"
    if grep -q 'Headphones' <<<"$open"; then
        echo "ok   asound.conf parses; default -> hw:CARD=Headphones"
    else
        echo "FAIL asound.conf: default PCM does not resolve to the Headphones card: $open"; fail=1
    fi
fi

sed 's/\r$//' /lyra-os/mpd/mpd.conf > /etc/mpd.conf
mkdir -p /var/lib/lyra/music /var/lib/mpd/playlists /run/mpd
chown -R mpd:audio /var/lib/mpd /run/mpd 2>/dev/null || true
log="$(timeout 8 mpd --no-daemon --stderr /etc/mpd.conf 2>&1 || true)"
[ "${VERBOSE:-0}" = 1 ] && sed 's/^/    mpd| /' <<<"$log" | head -30
# Config problems (bad/unknown/deprecated options, syntax) - not plugin availability notices such
# as wildmidi's missing timidity.cfg or the absent state file in a fresh container.
bad="$(grep -iE 'config_file:|unrecognized|on line [0-9]+|line [0-9]+:|parse error|deprecated|unknown (parameter|setting|block)' <<<"$log" \
       | grep -v 'Decoder plugin' || true)"
if [ -n "$bad" ]; then
    echo "FAIL mpd.conf:"; sed 's/^/    /' <<<"$bad" | head -20; fail=1
else
    echo "ok   mpd.conf loads ($(mpd --version | head -1))"
fi
# NetworkManager's shared-mode dnsmasq reads /etc/NetworkManager/dnsmasq-shared.d/*.conf
sed 's/\r$//' /lyra-os/network/dnsmasq-shared-lyra.conf > /tmp/lyra-captive.conf
if out="$(dnsmasq --test --conf-file=/tmp/lyra-captive.conf 2>&1)"; then
    echo "ok   dnsmasq-shared captive config ($(dnsmasq --version | head -1 | cut -c1-30))"
else
    echo "FAIL dnsmasq-shared-lyra.conf: $out"; fail=1
fi
exit "$fail"
