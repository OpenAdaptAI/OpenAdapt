#!/usr/bin/env bash
# Re-sign an OpenAdapt macOS `.app` bundle with an enterprise Apple Developer
# or Enterprise Distribution identity, build a `.pkg` installer via
# `productbuild`, and emit SHA-256 checksums for Jamf Pro / Microsoft Intune.
#
# Usage:
#   ORG_IDENTITY="Developer ID Application: Example Corp (TEAMID1234)" \
#     scripts/resign_enterprise_macos.sh \
#       --app "/path/to/OpenAdapt Desktop.app" \
#       --output "dist/OpenAdapt-Desktop-Enterprise.pkg"
#
# Optional flags:
#   --sign <identity>            Application signing identity (or ORG_IDENTITY env)
#   --installer-sign <identity>  Installer signing identity (or ORG_INSTALLER_IDENTITY env)
#   --entitlements <plist>       Path to Entitlements.plist (optional)
#   --install-location <dir>     Target directory for productbuild (default: /Applications)
#   --output <pkg_path>          Output .pkg path (default: ./OpenAdapt-Desktop-Enterprise.pkg)
#   -h, --help                   Show this help message

set -euo pipefail

usage() {
  cat <<'EOF'
Usage: resign_enterprise_macos.sh --app <path/to/OpenAdapt Desktop.app> [options]

Re-sign an OpenAdapt macOS .app bundle with your organization's Apple signing
identity, package it into a .pkg installer with productbuild, and generate
SHA-256 checksums for MDM deployment (Jamf Pro, Microsoft Intune, Kandji, etc.).

Required:
  --app <path>                 Path to the .app bundle to re-sign
  --sign <identity>            Code signing identity (or set ORG_IDENTITY env var)

Optional:
  --installer-sign <identity>  Installer signing identity for productbuild
                               (or set ORG_INSTALLER_IDENTITY env var)
  --entitlements <plist>       Entitlements plist to embed during codesign
  --install-location <dir>     Install destination (default: /Applications)
  --output <path.pkg>          Output .pkg path (default: ./OpenAdapt-Desktop-Enterprise.pkg)
  -h, --help                   Show this help text
EOF
}

APP_PATH=""
ORG_IDENTITY="${ORG_IDENTITY:-}"
ORG_INSTALLER_IDENTITY="${ORG_INSTALLER_IDENTITY:-}"
ENTITLEMENTS_PATH=""
INSTALL_LOCATION="/Applications"
OUTPUT_PKG="./OpenAdapt-Desktop-Enterprise.pkg"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --app)
      [[ $# -ge 2 ]] || { echo "error: --app requires a value" >&2; exit 2; }
      APP_PATH="$2"
      shift 2
      ;;
    --sign)
      [[ $# -ge 2 ]] || { echo "error: --sign requires a value" >&2; exit 2; }
      ORG_IDENTITY="$2"
      shift 2
      ;;
    --installer-sign)
      [[ $# -ge 2 ]] || { echo "error: --installer-sign requires a value" >&2; exit 2; }
      ORG_INSTALLER_IDENTITY="$2"
      shift 2
      ;;
    --entitlements)
      [[ $# -ge 2 ]] || { echo "error: --entitlements requires a value" >&2; exit 2; }
      ENTITLEMENTS_PATH="$2"
      shift 2
      ;;
    --install-location)
      [[ $# -ge 2 ]] || { echo "error: --install-location requires a value" >&2; exit 2; }
      INSTALL_LOCATION="$2"
      shift 2
      ;;
    --output)
      [[ $# -ge 2 ]] || { echo "error: --output requires a value" >&2; exit 2; }
      OUTPUT_PKG="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "error: this script must be run on macOS (Darwin)." >&2
  exit 1
fi

for required_cmd in codesign productbuild shasum xattr; do
  if ! command -v "$required_cmd" >/dev/null 2>&1; then
    echo "error: required macOS tool not found in PATH: $required_cmd" >&2
    exit 1
  fi
done

if [[ -z "$APP_PATH" ]]; then
  echo "error: --app is required." >&2
  usage >&2
  exit 2
fi

if [[ ! -d "$APP_PATH" || "${APP_PATH##*.}" != "app" ]]; then
  echo "error: --app must point to an existing .app bundle directory: $APP_PATH" >&2
  exit 2
fi

if [[ -z "$ORG_IDENTITY" ]]; then
  echo "error: signing identity is required via --sign or ORG_IDENTITY." >&2
  exit 2
fi

if [[ -n "$ENTITLEMENTS_PATH" && ! -f "$ENTITLEMENTS_PATH" ]]; then
  echo "error: entitlements file not found: $ENTITLEMENTS_PATH" >&2
  exit 2
fi

if [[ "${OUTPUT_PKG##*.}" != "pkg" ]]; then
  echo "error: --output must end with .pkg: $OUTPUT_PKG" >&2
  exit 2
fi

OUTPUT_DIR="$(dirname -- "$OUTPUT_PKG")"
mkdir -p -- "$OUTPUT_DIR"

echo "[1/4] Clearing any quarantine extended attributes on app bundle..."
xattr -dr com.apple.quarantine "$APP_PATH" 2>/dev/null || true

echo "[2/4] Re-signing application bundle with enterprise identity..."
codesign_args=(
  --deep
  --force
  --options runtime
  --timestamp
  --sign "$ORG_IDENTITY"
)
if [[ -n "$ENTITLEMENTS_PATH" ]]; then
  codesign_args+=(--entitlements "$ENTITLEMENTS_PATH")
fi

codesign "${codesign_args[@]}" -- "$APP_PATH"

echo "[3/4] Verifying code signature..."
codesign --verify --deep --strict --verbose=2 -- "$APP_PATH"

echo "[4/4] Building macOS installer package (.pkg) via productbuild..."
productbuild_args=(
  --component "$APP_PATH" "$INSTALL_LOCATION"
)
if [[ -n "$ORG_INSTALLER_IDENTITY" ]]; then
  productbuild_args+=(--sign "$ORG_INSTALLER_IDENTITY")
else
  echo "note: ORG_INSTALLER_IDENTITY / --installer-sign not set; building unsigned .pkg (app bundle inside is signed)." >&2
fi

productbuild "${productbuild_args[@]}" "$OUTPUT_PKG"

CHECKSUM_FILE="${OUTPUT_PKG}.sha256"
shasum -a 256 -- "$OUTPUT_PKG" | tee -- "$CHECKSUM_FILE"

echo ""
echo "Enterprise macOS package ready:"
echo "  Package:  $OUTPUT_PKG"
echo "  Checksum: $CHECKSUM_FILE"
echo ""
echo "Next steps for MDM deployment (Jamf Pro / Microsoft Intune):"
echo "  1. (Optional) Notarize with: xcrun notarytool submit \"$OUTPUT_PKG\" --keychain-profile <profile> --wait"
echo "  2. (Optional) Staple ticket:  xcrun stapler staple \"$OUTPUT_PKG\""
echo "  3. Upload \"$OUTPUT_PKG\" and verify its SHA-256 digest from \"$CHECKSUM_FILE\"."
