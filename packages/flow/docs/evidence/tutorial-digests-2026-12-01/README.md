# Quickstart tutorial bundle digests, 2026-12-01

OpenAdapt Cloud lists a published tutorial Seal in its public receipt gallery
only when the Seal's bundle digest is in `RECEIPT_GALLERY_SAMPLE_BUNDLE_DIGESTS`.
From launcher 1.27.0 with openadapt-flow 4.1.0, `openadapt quickstart` compiles
the MockMed tutorial with a fixed seed (#2881). The digest is then the same
on every run on one platform, but it differs between platforms because
rendering differs.

Each row below ran `openadapt quickstart` twice and read
`bundle/manifest.json` `content_digest`. Every row was stable: both runs gave
the same digest. Every bundle used the default encrypted-at-rest path.

| Platform | Where | Packages | Digest |
|---|---|---|---|
| macOS arm64 | developer Mac, fresh venv | PyPI openadapt 1.27.0, openadapt-flow 4.1.0 | `0415ae8cad2b953670f77c15e7cba42d556475af3f0c12ecf5fdcdf84a2a26b6` |
| macOS arm64 | GitHub `macos-latest` | PyPI openadapt 1.27.0, openadapt-flow 4.1.0 | `c79eaaaa0cfc747fd4243acfc8e0c96c5885028ee8c53eb16f7630265c11fc24` |
| Linux x86_64 | GitHub `ubuntu-24.04` | PyPI openadapt 1.27.0, openadapt-flow 4.1.0 | `5afe8cc2f1211b7c360a552513620dcef9a57fc6bcc57b1976237fb3009ef3b6` |
| Linux arm64 | GitHub `ubuntu-24.04-arm` | PyPI openadapt 1.27.0, openadapt-flow 4.1.0 | `122acb7ab75e5c7931334830b6557cdba2b11aa44c3dff365d0d3315cc1a0210` |
| Windows x86_64 | GitHub `windows-latest` | PyPI openadapt 1.27.0, openadapt-flow 4.1.0 | `d5a5525a913aa3065f66e70fd309663b7de94dbab1f61f578772d0823727146c` |
| Linux arm64 | Docker `linux/arm64` on a developer Mac | #2881 head, before release | `e255ebe9e866bd8ce2f6c45ea88b2a3aad6be75eae3b50abe54f700e118d0d0e` |

The GitHub rows come from run 46757906338 on a temporary branch. That branch
held a copy of the #2886 `tutorial-digests` workflow that installed
`openadapt==1.27.0` from PyPI instead of the checkout; the branch is deleted.
The JSON files here are that run's `result.json` artifacts.

## What the numbers do and do not show

- Four platforms were measured both before the release, on the #2881 code, and
  after it: the developer Mac, the macOS runner, Linux x86_64 and Windows. All
  four gave the same digest both times. So the Flow changes merged between
  #2881 and the 4.1.0 release did not change the tutorial bundle.
- The two Linux arm64 environments give different digests. Machine and
  environment matter, not only the OS and CPU architecture. The developer Mac
  and the macOS runner differ for the same reason.
- The Docker arm64 digest was not re-measured on the released packages,
  because Docker was not running at the time. It is pinned because the four
  platforms that could be compared did not change.
- A machine that matches none of these environments gets a digest that is
  not listed. Its tutorial Seal is still published, but it is not
  auto-listed in the gallery. That fails closed.

All six digests are set in Cloud production in
`RECEIPT_GALLERY_SAMPLE_BUNDLE_DIGESTS`.
