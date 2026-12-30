"""Maintainer dependency-drift diagnosis and DriftBench tooling.

This package is strictly offline/maintainer tooling in the root ``openadapt``
launcher. Nothing under ``packages/`` (``openadapt-flow``, ``openadapt-types``,
``openadapt-capture``, ``openadapt-agent``, ``openadapt-verify``) may import
this package or call Exa at runtime.
"""

from __future__ import annotations

__all__ = [
    "baselines",
    "cases",
    "diagnose",
    "exa_client",
    "sanitizer",
]
