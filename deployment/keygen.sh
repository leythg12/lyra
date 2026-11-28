#!/usr/bin/env bash
# Generate the LYRA release signing key (Ed25519). Run ONCE, then back the private key up.
#
#   deployment/keygen.sh            private key -> $LYRA_SIGNING_KEY (default ~/.lyra/keys/lyra-release.key)
#                                   public key  -> pi/os/update/keys/lyra-release.pub (commit this)
#   deployment/keygen.sh --rotate   new key for a key rotation:
#                                   private -> ~/.lyra/keys/lyra-release-next.key
#                                   public  -> pi/os/update/keys/lyra-release-next.pub
#                                   (see docs/UPDATES.md, "Key rotation")
#   options: --pub FILE  write the public key elsewhere
#
# Refuses to overwrite an existing private key and never writes a private key inside the repository.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROTATE=0 PUB=""
while [ $# -gt 0 ]; do
    case "$1" in
        --rotate) ROTATE=1 ;;
        --pub) PUB="$2"; shift ;;
        -h|--help) sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "keygen: unknown option $1" >&2; exit 2 ;;
    esac
    shift
done

if [ "$ROTATE" = 1 ]; then
    KEY="${LYRA_SIGNING_KEY_NEXT:-$HOME/.lyra/keys/lyra-release-next.key}"
    PUB="${PUB:-$REPO/pi/os/update/keys/lyra-release-next.pub}"
else
    KEY="${LYRA_SIGNING_KEY:-$HOME/.lyra/keys/lyra-release.key}"
    PUB="${PUB:-$REPO/pi/os/update/keys/lyra-release.pub}"
fi

command -v openssl >/dev/null || { echo "keygen: openssl not found" >&2; exit 1; }
if [ -e "$KEY" ]; then
    echo "keygen: $KEY already exists - refusing to overwrite a signing key." >&2
    echo "        (Losing or replacing it means devices stop accepting your releases.)" >&2
    exit 1
fi
mkdir -p "$(dirname "$KEY")"
KEY_DIR="$(cd "$(dirname "$KEY")" && pwd)"
KEY="$KEY_DIR/$(basename "$KEY")"
case "$KEY/" in
    "$REPO"/*) echo "keygen: refusing to write a private key inside the repository ($KEY)" >&2; exit 1 ;;
esac
chmod 700 "$KEY_DIR" 2>/dev/null || true

umask 077
openssl genpkey -algorithm ed25519 -out "$KEY"
chmod 600 "$KEY"
mkdir -p "$(dirname "$PUB")"
umask 022
openssl pkey -in "$KEY" -pubout -out "$PUB"
chmod 644 "$PUB"

echo "LYRA release key created."
echo "  private key: $KEY  (mode 600 - NEVER commit or share it)"
echo "  public key : $PUB  (commit it: devices trust releases signed with this key)"
echo
echo "BACK UP THE PRIVATE KEY NOW (offline: password manager, encrypted USB stick)."
echo "Without it you cannot publish updates that existing LYRA devices accept."
