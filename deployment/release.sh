#!/usr/bin/env bash
# Build, sign and publish a LYRA OTA release (Linux / WSL bash).
#
#   deployment/release.sh <version> [--channel stable|beta] [--no-upload] [--skip-tests]
#                         [--changelog FILE] [--min-compatible VER] [--requires-reboot]
#                         [--rotate-to PUBFILE] [--no-tag]
#
# 1. checks: clean git tree, <version> == VERSION in pi/lyra/config.py at HEAD, tag v<version> unused
# 2. runs the Pi test suite and the emoji lint (unless --skip-tests)
# 3. builds the bundle from `git archive HEAD` (uncommitted files never ship), signs the manifest
#    with $LYRA_SIGNING_KEY (default ~/.lyra/keys/lyra-release.key) and verifies it again with the
#    public keys committed in pi/os/update/keys/
# 4. writes dist/releases/lyra-<version>.tar.gz (+ .sha256)
# 5. uploads + publishes it via the cloud admin API (unless --no-upload):
#    LYRA_CLOUD_URL (default https://music.leyth.dev), LYRA_RELEASE_TOKEN (required)
# 6. creates the annotated tag v<version> locally and prints the push command
#
# Defaults read from the committed tree: deployment/release/required-packages.txt,
# deployment/release/min-compatible-version, deployment/release/migrations/<version>.json,
# deployment/release/changelog/<version>.md.
set -euo pipefail

die()  { echo "[lyra-release] ERROR: $*" >&2; exit 1; }
log()  { echo "[lyra-release] $*"; }

[ "$(uname -s)" = Linux ] || die "run this in Linux or WSL bash (uname: $(uname -s))"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"

VERSION="" CHANNEL=stable UPLOAD=1 TESTS=1 CHANGELOG="" MIN_COMPAT="" REBOOT=0 ROTATE="" TAG=1
while [ $# -gt 0 ]; do
    case "$1" in
        --channel) CHANNEL="$2"; shift ;;
        --no-upload) UPLOAD=0 ;;
        --skip-tests) TESTS=0 ;;
        --changelog) CHANGELOG="$(cd "$(dirname "$2")" && pwd)/$(basename "$2")"; shift ;;
        --min-compatible) MIN_COMPAT="$2"; shift ;;
        --requires-reboot) REBOOT=1 ;;
        --rotate-to) ROTATE="$(cd "$(dirname "$2")" && pwd)/$(basename "$2")"; shift ;;
        --no-tag) TAG=0 ;;
        -h|--help) sed -n '2,21p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        -*) die "unknown option $1" ;;
        *) [ -z "$VERSION" ] || die "only one version"; VERSION="$1" ;;
    esac
    shift
done

[ -n "$VERSION" ] || die "usage: deployment/release.sh <MAJOR.MINOR.PATCH> [options]"
[[ "$VERSION" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || die "version must be MAJOR.MINOR.PATCH"
case "$CHANNEL" in stable|beta) ;; *) die "--channel must be stable or beta" ;; esac
KEY="${LYRA_SIGNING_KEY:-$HOME/.lyra/keys/lyra-release.key}"
[ -f "$KEY" ] || die "signing key $KEY not found (deployment/keygen.sh creates it; or set LYRA_SIGNING_KEY)"
command -v git >/dev/null || die "git not found"
command -v python3 >/dev/null || die "python3 not found"
python3 -c 'import cryptography' 2>/dev/null \
    || die "python3 cryptography missing (sudo apt install python3-cryptography, or pip install --user cryptography)"
if [ "$UPLOAD" = 1 ]; then
    command -v curl >/dev/null || die "curl not found"
    [ -n "${LYRA_RELEASE_TOKEN:-}" ] || die "LYRA_RELEASE_TOKEN is not set (or use --no-upload)"
fi

# ---- 1. checks -----------------------------------------------------------------------------------
git rev-parse --verify -q HEAD >/dev/null || die "no commit yet"
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    git status --short --untracked-files=no >&2
    die "the working tree has uncommitted changes - commit or stash them first"
fi
if [ -n "$(git status --porcelain)" ]; then
    log "note: untracked files exist; they are not part of the release (git archive HEAD)"
fi
CODE_VERSION="$(git show HEAD:pi/lyra/config.py | sed -n 's/^VERSION *= *"\(.*\)"/\1/p')"
if [ "$CODE_VERSION" != "$VERSION" ]; then
    echo "[lyra-release] pi/lyra/config.py at HEAD says VERSION = \"$CODE_VERSION\", not \"$VERSION\"." >&2
    echo "[lyra-release] To bump: edit pi/lyra/config.py (VERSION = \"$VERSION\") and" >&2
    echo "[lyra-release]   deployment/image-builder/VERSION, commit, then run this again." >&2
    exit 1
fi
if [ "$TAG" = 1 ] && git rev-parse -q --verify "refs/tags/v$VERSION" >/dev/null; then
    die "tag v$VERSION already exists"
fi
COMMIT="$(git rev-parse HEAD)"

# ---- 2. tests ------------------------------------------------------------------------------------
if [ "$TESTS" = 1 ]; then
    log "running the Pi test suite"
    python3 -m unittest discover -s pi/tests -t pi -q || die "tests failed"
    python3 tools/lint_no_emoji.py || die "emoji lint failed"
else
    log "skipping tests (--skip-tests)"
fi

# ---- 3. build + sign + verify --------------------------------------------------------------------
WORK="$(mktemp -d "${TMPDIR:-/tmp}/lyra-release.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$WORK/src"
git archive --format=tar HEAD pi/lyra pi/os pi/scripts deployment/installation deployment/release \
    | tar -x -C "$WORK/src"
REL="$WORK/src/deployment/release"

ARGS=(--src "$WORK/src" --version "$VERSION" --channel "$CHANNEL" --key "$KEY" --git-commit "$COMMIT")
if [ -z "$MIN_COMPAT" ] && [ -f "$REL/min-compatible-version" ]; then
    MIN_COMPAT="$(tr -d ' \t\r\n' < "$REL/min-compatible-version")"
fi
[ -n "$MIN_COMPAT" ] && ARGS+=(--min-compatible "$MIN_COMPAT")
[ -f "$REL/required-packages.txt" ] && ARGS+=(--packages-file "$REL/required-packages.txt")
[ -f "$REL/migrations/$VERSION.json" ] && ARGS+=(--migrations "$REL/migrations/$VERSION.json")
if [ -z "$CHANGELOG" ] && [ -f "$REL/changelog/$VERSION.md" ]; then CHANGELOG="$REL/changelog/$VERSION.md"; fi
if [ -z "$CHANGELOG" ]; then
    CHANGELOG="$WORK/changelog.txt"
    PREV_TAG="$(git describe --tags --abbrev=0 --match 'v[0-9]*' HEAD 2>/dev/null || true)"
    if [ -n "$PREV_TAG" ]; then git log --no-merges --format='- %s' "$PREV_TAG..HEAD" | head -n 60 > "$CHANGELOG"
    else git log --no-merges --format='- %s' -n 30 > "$CHANGELOG"; fi
fi
ARGS+=(--changelog "$CHANGELOG")
[ "$REBOOT" = 1 ] && ARGS+=(--requires-reboot)
[ -n "$ROTATE" ] && ARGS+=(--rotate-to "$ROTATE")

OUT_DIR="$REPO/dist/releases"
OUT="$OUT_DIR/lyra-$VERSION.tar.gz"
mkdir -p "$OUT_DIR"
log "building and signing lyra-$VERSION.tar.gz ($CHANNEL)"
PYTHONPATH="$WORK/src/pi" PYTHONDONTWRITEBYTECODE=1 python3 -m lyra.update.bundle build "${ARGS[@]}" --out "$OUT" \
    || die "bundle build failed"

log "verifying the bundle with the committed public keys (pi/os/update/keys)"
ls "$WORK/src/pi/os/update/keys/"*.pub >/dev/null 2>&1 || die "no public key committed in pi/os/update/keys (run deployment/keygen.sh and commit the .pub)"
PYTHONPATH="$WORK/src/pi" PYTHONDONTWRITEBYTECODE=1 python3 -m lyra.update.bundle verify "$OUT" \
    --keys "$WORK/src/pi/os/update/keys" > "$WORK/verify.json" \
    || { rm -f "$OUT"; die "the signed bundle does not verify with the committed public key(s) - wrong signing key?"; }
SHA="$(sha256sum "$OUT" | awk '{print $1}')"
SIZE="$(stat -c %s "$OUT")"
echo "$SHA  lyra-$VERSION.tar.gz" > "$OUT.sha256"
log "dist/releases/lyra-$VERSION.tar.gz  $SIZE bytes  sha256 $SHA"

# ---- 5. upload + publish -------------------------------------------------------------------------
if [ "$UPLOAD" = 1 ]; then
    CLOUD="${LYRA_CLOUD_URL:-https://music.leyth.dev}"
    CLOUD="${CLOUD%/}"
    case "$CLOUD" in https://*|http://localhost*|http://127.0.0.1*) ;; *) die "LYRA_CLOUD_URL must be https://" ;; esac
    HDR="$WORK/auth.hdr"
    ( umask 077; printf 'Authorization: Bearer %s\n' "$LYRA_RELEASE_TOKEN" > "$HDR" )
    log "uploading to $CLOUD"
    curl -sS --fail-with-body -H @"$HDR" -H 'Content-Type: application/gzip' -X PUT \
        --data-binary @"$OUT" "$CLOUD/api/v1/admin/releases/$VERSION/bundle" -o "$WORK/put.json" \
        || { cat "$WORK/put.json" >&2 2>/dev/null || true; die "upload failed"; }
    REMOTE_SHA="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("sha256",""))' "$WORK/put.json")"
    [ "$REMOTE_SHA" = "$SHA" ] || die "cloud computed sha256 $REMOTE_SHA, expected $SHA"
    python3 - "$WORK/verify.json" "$CHANGELOG" "$SHA" > "$WORK/publish.json" <<'PY'
import json, sys
v = json.load(open(sys.argv[1]))
print(json.dumps({"channel": v["channel"], "min_compatible_version": v["min_compatible_version"],
                  "requires_reboot": v["requires_reboot"], "changelog": open(sys.argv[2], encoding="utf-8").read(),
                  "sha256": sys.argv[3]}))
PY
    curl -sS --fail-with-body -H @"$HDR" -H 'Content-Type: application/json' -X POST \
        --data-binary @"$WORK/publish.json" "$CLOUD/api/v1/admin/releases/$VERSION" -o "$WORK/pub.json" \
        || { cat "$WORK/pub.json" >&2 2>/dev/null || true; die "publish failed (bundle uploaded but not published)"; }
    log "published $VERSION on the $CHANNEL channel"
else
    log "not uploading (--no-upload)"
fi

# ---- 6. tag --------------------------------------------------------------------------------------
if [ "$TAG" = 1 ]; then
    git tag -a "v$VERSION" -m "LYRA $VERSION ($CHANNEL)" "$COMMIT"
    log "tagged v$VERSION (local). Push it with:  git push origin v$VERSION"
fi
log "done"
