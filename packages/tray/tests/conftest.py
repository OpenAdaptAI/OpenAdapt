"""Shared test setup."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_usage_stats(monkeypatch):
    """Keep tests from sending usage stats, whatever this computer's settings say."""
    monkeypatch.setenv("DO_NOT_TRACK", "1")
