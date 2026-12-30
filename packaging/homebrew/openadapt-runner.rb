# Homebrew formula template for OpenAdapt Runner (macOS $0 CLI distribution).
#
# Installing via Homebrew builds a local Python virtualenv under Homebrew's
# prefix and avoids macOS Gatekeeper `.dmg` quarantine (`com.apple.quarantine`)
# without requiring an Apple Developer Program subscription.
#
# Usage (from a tap or local checkout):
#   brew install --formula packaging/homebrew/openadapt-runner.rb
#
# Maintainers: update `url` and `sha256` to the published release tarball and
# its SHA-256 digest before publishing to a Homebrew tap.

class OpenadaptRunner < Formula
  include Language::Python::Virtualenv

  desc "Open-source verified execution layer and governed runner for computer-use agents"
  homepage "https://openadapt.ai"
  url "https://github.com/OpenAdaptAI/OpenAdapt/archive/refs/tags/v1.28.0.tar.gz"
  sha256 "REPLACE_WITH_RELEASE_TARBALL_SHA256"
  license "MIT"
  head "https://github.com/OpenAdaptAI/OpenAdapt.git", branch: "main"

  depends_on "python@3.12"

  def install
    venv = virtualenv_create(libexec, "python3.12")
    venv.pip_install_and_link buildpath
    bin.install_symlink bin/"openadapt" => "openadapt-runner"
  end

  def caveats
    <<~EOS
      OpenAdapt Runner has been installed as a native CLI tool without a `.dmg`
      bundle, so macOS Gatekeeper quarantine does not apply.

      Quick verification:
        openadapt --help
        openadapt-runner --help

      On macOS, grant Accessibility and Screen Recording permissions to your
      terminal application in:
        System Settings > Privacy & Security
    EOS
  end

  test do
    output = shell_output("#{bin}/openadapt-runner --help")
    assert_match "openadapt", output.downcase
  end
end
