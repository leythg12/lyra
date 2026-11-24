#!/bin/sh
# LYRA OS — start the bluez-alsa daemon as an A2DP *source* (the Pi sends audio to speakers).
# Installed to /usr/local/lib/lyra/bluealsa-lyra (mode 0755) and used by the systemd drop-in
# bluealsa.service.d/lyra.conf.
#
# Works with both Debian packages:
#   trixie   bluez-alsa-utils 4.x : daemon /usr/bin/bluealsad, CLI bluealsactl
#   bookworm bluez-alsa-utils 3.x : daemon /usr/bin/bluealsa,  CLI bluealsa-cli
#
# Options (present in 3.x and 4.x):
#   -p a2dp-source   only the A2DP source profile (no HFP/HSP: less RAM, no phone-call profile
#                    competing for the link, the headset microphone is never opened)
#   --keep-alive=5   keep the transport open 5 s after MPD closes the PCM (pause/seek/next
#                    track) so sinks do not drop and re-negotiate the stream between tracks
# Codecs are NOT forced: SBC is always available; AAC / aptX / LDAC are used automatically if the
# Debian build includes them and the sink supports them.
set -eu
for daemon in /usr/bin/bluealsad /usr/bin/bluealsa; do
    if [ -x "$daemon" ]; then
        exec "$daemon" -p a2dp-source --keep-alive=5 "$@"
    fi
done
echo "bluealsa-lyra: no bluez-alsa daemon found (apt install bluez-alsa-utils)" >&2
exit 1
