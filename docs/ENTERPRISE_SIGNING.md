# Code Signing and Zero-Cost Distribution Guide

This guide explains how OpenAdapt is signed and distributed across Windows and macOS, including zero-cost CLI installation on macOS and enterprise IT self-signing for managed fleets.

## 1. Windows: SignPath Open-Source Signing (Default)

Official OpenAdapt Windows releases (`.msi` and `.exe` installers) are signed through the [SignPath Foundation](https://signpath.org/) open-source code signing program.

- **Default trust:** Signed installers pass Windows SmartScreen and Authenticode checks without requiring per-organization setup.
- **Verification:** Check the publisher certificate and SHA-256 digest before deploying to managed endpoints:

```powershell
Get-AuthenticodeSignature .\OpenAdapt-Desktop-Setup.exe | Format-List
Get-FileHash .\OpenAdapt-Desktop-Setup.exe -Algorithm SHA256
```

- **Internal PKI override:** Organizations that enforce Windows Defender Application Control (WDAC) or AppLocker with an internal root CA can re-sign the installer with their internal `signtool.exe` certificate or allowlist the published SHA-256 hash.

## 2. macOS: $0 CLI Distribution (No Gatekeeper `.dmg` Quarantine)

For developers and technical operators who want to run OpenAdapt on macOS without a paid Apple Developer Program subscription or `.dmg` Gatekeeper prompts, install the CLI and runner directly from Python or Homebrew. Because these methods install native command-line entrypoints rather than a quarantined `.dmg` download, macOS Gatekeeper quarantine does not block execution.

### Option A: `uv tool` (recommended)

```bash
uv tool install --python 3.12 openadapt
openadapt --help
```

### Option B: `pipx`

```bash
pipx install --python python3.12 openadapt
openadapt --help
```

### Option C: Homebrew Formula

A domain-agnostic Homebrew formula template is provided at [packaging/homebrew/openadapt-runner.rb](../packaging/homebrew/openadapt-runner.rb). It creates an isolated Python 3.12 virtualenv and exposes both `openadapt` and `openadapt-runner`:

```bash
brew install --formula packaging/homebrew/openadapt-runner.rb
openadapt-runner --help
```

> **macOS permissions:** After installing the CLI, grant **Accessibility** and **Screen Recording** permissions to your terminal application under **System Settings > Privacy & Security** (see [docs/permissions-macos.md](permissions-macos.md)).

## 3. Enterprise IT Self-Signing on macOS (Jamf Pro / Microsoft Intune)

Organizations deploying the `OpenAdapt Desktop.app` bundle to managed macOS fleets can re-sign the application with their own Apple Developer ID or Apple Enterprise Distribution certificate using [scripts/resign_enterprise_macos.sh](../scripts/resign_enterprise_macos.sh).

### Prerequisites

- A macOS build or packaging machine with Xcode Command Line Tools (`codesign`, `productbuild`, `shasum`).
- Your organization's **Developer ID Application** (or Enterprise) certificate installed in the macOS Keychain.
- Optionally, a **Developer ID Installer** certificate for signing the `.pkg` wrapper, and `packages/desktop/src-tauri/Entitlements.plist` if hardened-runtime entitlements are required.

### Re-Sign and Package

```bash
# List available signing identities in your keychain
security find-identity -v -p codesigning

# Re-sign the .app bundle, build a .pkg, and generate a .sha256 checksum
ORG_IDENTITY="Developer ID Application: Example Corp (TEAMID1234)" \
ORG_INSTALLER_IDENTITY="Developer ID Installer: Example Corp (TEAMID1234)" \
  scripts/resign_enterprise_macos.sh \
    --app "/path/to/OpenAdapt Desktop.app" \
    --entitlements "packages/desktop/src-tauri/Entitlements.plist" \
    --output "dist/OpenAdapt-Desktop-Enterprise.pkg"
```

### What the Script Does

1. Strips any `com.apple.quarantine` extended attribute from the input `.app` bundle.
2. Re-signs the bundle with hardened runtime enabled (`codesign --deep --force --options runtime --timestamp --sign "$ORG_IDENTITY"`).
3. Verifies the signature strictly (`codesign --verify --deep --strict --verbose=2`).
4. Packages the signed `.app` into a `.pkg` installer targeting `/Applications` via `productbuild`.
5. Writes the SHA-256 digest to `<output>.pkg.sha256` for upload verification in Jamf Pro, Microsoft Intune, or Kandji.

### Optional Notarization

If your MDM policy requires notarized packages on unmanaged or off-network Macs:

```bash
xcrun notarytool submit dist/OpenAdapt-Desktop-Enterprise.pkg \
  --keychain-profile "AC_NOTARY_PROFILE" \
  --wait
xcrun stapler staple dist/OpenAdapt-Desktop-Enterprise.pkg
```
