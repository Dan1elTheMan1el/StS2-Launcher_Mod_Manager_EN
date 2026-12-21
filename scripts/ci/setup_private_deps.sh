#!/usr/bin/env bash
# One-time (and per-game-update) setup for the GitHub Actions build.
#
# Run this on the machine that has your local build working (it needs the
# files that can't be public). It:
#   1. Gathers sts2.dll (+ .pdb/.deps.json if present) and fmod.jar
#   2. Pushes them to a PRIVATE repo (default <you>/sts2-build-private),
#      creating it if needed
#   3. Adds a read-only deploy key to that private repo and stores the
#      private half as the PRIVATE_DEPS_SSH_KEY secret on this fork
#   4. Stores your APK signing keystore as SIGNING_KEYSTORE_BASE64 (+ password
#      and alias), so CI-built APKs install over your existing releases
#
# Re-run it after a game update to refresh sts2.dll (the key/secrets are only
# created if missing; pass --rotate-key to replace the deploy key).
#
# Requirements: gh (logged in), git, ssh-keygen, keytool (for the fingerprint check).
#
# Options / env:
#   --private-repo OWNER/NAME   (env PRIVATE_REPO)   default: <owner>/sts2-build-private
#   --sts2-dll PATH             (env STS2_DLL)       default: auto-detect
#   --fmod-jar PATH             (env FMOD_JAR)       default: auto-detect
#   --keystore PATH             (env KEYSTORE)       default: ~/.android/debug.keystore
#   --keystore-pass PASS        (env KEYSTORE_PASS)  default: android
#   --key-alias ALIAS           (env KEY_ALIAS)      default: androiddebugkey
#   --skip-signing              don't touch the signing secrets
#   --rotate-key                replace the deploy key even if the secret exists
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
REQ="${REQ_FILES:-$ROOT/../req_files}"
PRIVATE_REPO="${PRIVATE_REPO:-}"
STS2_DLL="${STS2_DLL:-}"
FMOD_JAR="${FMOD_JAR:-}"
KEYSTORE="${KEYSTORE:-$HOME/.android/debug.keystore}"
KEYSTORE_PASS="${KEYSTORE_PASS:-android}"
KEY_ALIAS="${KEY_ALIAS:-androiddebugkey}"
SKIP_SIGNING=false
ROTATE_KEY=false

# SHA-256 of the certificate that signed the v0.4.2 release on this fork
# (CN=Android Debug). If your keystore matches, CI builds update in place.
RELEASED_CERT_SHA256="95ba849dc08457dd3bc53ef86c54a35f5e1bb75d6f450ccc34e29addb395caac"

while [ $# -gt 0 ]; do
    case "$1" in
        --private-repo) PRIVATE_REPO="$2"; shift ;;
        --sts2-dll) STS2_DLL="$2"; shift ;;
        --fmod-jar) FMOD_JAR="$2"; shift ;;
        --keystore) KEYSTORE="$2"; shift ;;
        --keystore-pass) KEYSTORE_PASS="$2"; shift ;;
        --key-alias) KEY_ALIAS="$2"; shift ;;
        --skip-signing) SKIP_SIGNING=true ;;
        --rotate-key) ROTATE_KEY=true ;;
        -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
        *) echo "Unknown option: $1" >&2; exit 1 ;;
    esac
    shift
done

log() { echo "==> $*"; }
fail() { echo "ERROR: $*" >&2; exit 1; }
first_file() { for f in "$@"; do [ -n "$f" ] && [ -f "$f" ] && { echo "$f"; return 0; }; done; return 1; }

command -v gh >/dev/null || fail "GitHub CLI (gh) not installed"
gh auth status >/dev/null 2>&1 || fail "gh is not logged in (run: gh auth login)"

# This fork, from the origin remote (avoids gh picking the upstream parent).
ORIGIN_URL="$(git -C "$ROOT" remote get-url origin)"
FORK_REPO="$(echo "$ORIGIN_URL" | sed -E 's#(\.git)?$##; s#.*github\.com[:/]##')"
OWNER="${FORK_REPO%%/*}"
PRIVATE_REPO="${PRIVATE_REPO:-$OWNER/sts2-build-private}"
log "Fork: $FORK_REPO   Private deps repo: $PRIVATE_REPO"

# ---------------------------------------------------------------- 1. gather
STS2_DLL="$(first_file "$STS2_DLL" \
    "$ROOT/upstream/godot-export/.godot/mono/publish/arm64/sts2.dll" \
    "$REQ/data_sts2_macos_arm64/sts2.dll")" \
    || fail "sts2.dll not found. Pass --sts2-dll PATH (it's in the game's data_sts2_* folder)."

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
BUNDLE="$WORK/bundle"
mkdir -p "$BUNDLE"

if ! FMOD_JAR="$(first_file "$FMOD_JAR" \
        "$ROOT/android/libs/release/fmod.jar" \
        "$ROOT/vendor/fmod-sdk/api/core/lib/fmod.jar" \
        "$REQ/fmod-android-2.03.13/fmod.jar")"; then
    TARBALL="$REQ/fmodstudioapi20313android.tar.gz"
    [ -f "$TARBALL" ] || fail "fmod.jar not found. Pass --fmod-jar PATH (FMOD SDK: api/core/lib/fmod.jar)."
    tar -xzf "$TARBALL" -C "$WORK" --include='*/api/core/lib/fmod.jar' 2>/dev/null \
        || tar -xzf "$TARBALL" -C "$WORK" --wildcards '*/api/core/lib/fmod.jar'
    FMOD_JAR="$(find "$WORK" -name fmod.jar | head -1)"
fi

cp "$STS2_DLL" "$BUNDLE/sts2.dll"
for extra in sts2.pdb sts2.deps.json; do
    if [ -f "$(dirname "$STS2_DLL")/$extra" ]; then
        cp "$(dirname "$STS2_DLL")/$extra" "$BUNDLE/"
    fi
done
cp "$FMOD_JAR" "$BUNDLE/fmod.jar"
log "sts2.dll  <- $STS2_DLL ($(du -h "$STS2_DLL" | cut -f1))"
log "fmod.jar  <- $FMOD_JAR"

cat > "$BUNDLE/README.md" <<EOF
# Private build inputs for $FORK_REPO

**Keep this repository private.** These files are not redistributable:

| File | What | Used for |
|------|------|----------|
| \`sts2.dll\` | Slay the Spire 2 game assembly | compile-time reference for STS2Mobile.dll (not shipped in the APK) |
| \`fmod.jar\` | FMOD Studio API Android Java glue (FMOD SDK) | packaged into the APK; libfmod.so calls into it |

Optional overrides (used instead of the upstream APK's copies if present):
\`libfmod.so\`, \`libfmodstudio.so\`, \`libGodotFmod.android.template_release.arm64.so\`.

Updated by \`scripts/ci/setup_private_deps.sh\` in the fork. Read by the
fork's \`Build APK\` workflow through a read-only deploy key.
EOF

# ---------------------------------------------------------------- 2. push
if ! gh repo view "$PRIVATE_REPO" >/dev/null 2>&1; then
    log "Creating private repo $PRIVATE_REPO"
    gh repo create "$PRIVATE_REPO" --private \
        --description "Private build inputs for $FORK_REPO CI (do not make public)"
fi
VIS="$(gh repo view "$PRIVATE_REPO" --json visibility -q .visibility)"
[ "$VIS" = "PRIVATE" ] || fail "$PRIVATE_REPO is $VIS — it must be private."

(
    cd "$BUNDLE"
    git init -q -b main
    git add -A
    git -c user.name="$(git -C "$ROOT" config user.name || echo ci-setup)" \
        -c user.email="$(git -C "$ROOT" config user.email || echo ci-setup@users.noreply.github.com)" \
        commit -q -m "Update private build inputs ($(date -u +%Y-%m-%d))"
    # Single-commit history keeps the repo small across game updates.
    git -c credential.helper= -c 'credential.helper=!gh auth git-credential' \
        push -q --force "https://github.com/$PRIVATE_REPO.git" main
)
log "Pushed bundle to $PRIVATE_REPO"

# ---------------------------------------------------------------- 3. deploy key
HAS_SECRET=false
if grep -q '^PRIVATE_DEPS_SSH_KEY' <<< "$(gh secret list -R "$FORK_REPO" 2>/dev/null)"; then
    HAS_SECRET=true
fi
if [ "$HAS_SECRET" = false ] || [ "$ROTATE_KEY" = true ]; then
    log "Creating read-only deploy key"
    ssh-keygen -q -t ed25519 -N "" -C "ci-read@$FORK_REPO" -f "$WORK/deploy_key"
    gh repo deploy-key add "$WORK/deploy_key.pub" -R "$PRIVATE_REPO" \
        --title "CI read access for $FORK_REPO ($(date -u +%Y-%m-%d))"
    gh secret set PRIVATE_DEPS_SSH_KEY -R "$FORK_REPO" < "$WORK/deploy_key"
    rm -f "$WORK/deploy_key" "$WORK/deploy_key.pub"
    log "Secret PRIVATE_DEPS_SSH_KEY set on $FORK_REPO"
else
    log "PRIVATE_DEPS_SSH_KEY already set (use --rotate-key to replace)"
fi
if [ "$PRIVATE_REPO" != "$OWNER/sts2-build-private" ]; then
    gh variable set PRIVATE_DEPS_REPO -R "$FORK_REPO" --body "$PRIVATE_REPO"
fi

# ---------------------------------------------------------------- 4. signing
if [ "$SKIP_SIGNING" = false ]; then
    [ -f "$KEYSTORE" ] || fail "Keystore $KEYSTORE not found (pass --keystore or --skip-signing)"
    FP="$(keytool -list -v -keystore "$KEYSTORE" -storepass "$KEYSTORE_PASS" -alias "$KEY_ALIAS" 2>/dev/null \
        | awk -F': ' '/SHA256:/{print $2; exit}' | tr -d ': ' | tr '[:upper:]' '[:lower:]')"
    [ -n "$FP" ] || fail "Couldn't read alias '$KEY_ALIAS' from $KEYSTORE with the given password"
    if [ "$FP" = "$RELEASED_CERT_SHA256" ]; then
        log "Keystore matches the key that signed your v0.4.2 release — updates will install in place"
    else
        echo "WARNING: $KEYSTORE ($FP) is NOT the key that signed your v0.4.2 release."
        echo "         CI-built APKs won't install over existing installs."
        read -r -p "Use it anyway? [y/N] " ans
        [[ "$ans" =~ ^[Yy]$ ]] || fail "Aborted; re-run with --keystore pointing at the right file"
    fi
    base64 < "$KEYSTORE" | tr -d '\n' | gh secret set SIGNING_KEYSTORE_BASE64 -R "$FORK_REPO"
    printf '%s' "$KEYSTORE_PASS" | gh secret set SIGNING_KEYSTORE_PASSWORD -R "$FORK_REPO"
    printf '%s' "$KEY_ALIAS" | gh secret set SIGNING_KEY_ALIAS -R "$FORK_REPO"
    log "Signing secrets set on $FORK_REPO"
fi

log "Done. Trigger a build: gh workflow run build.yml -R $FORK_REPO --ref main"
