"""Free GitHub Releases + PyPI JSON API baseline retriever ($0.00).

Used by DriftBench to compare Exa Search + /contents against free package
metadata endpoints on hit@3, wrong-version rate, false-upstream-attribution
rate, and USD cost per incident.
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from openadapt.drift.exa_client import default_cache_dir

GetJsonFn = Callable[[str, dict[str, str]], tuple[int, Any]]


def _urllib_get_json(url: str, headers: dict[str, str]) -> tuple[int, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        return exc.code, {"error": exc.read().decode("utf-8", errors="replace")}


class FreeMetadataClient:
    """Zero-cost retriever over PyPI JSON API and GitHub Releases API."""

    def __init__(
        self,
        *,
        cache_dir: Path | None = None,
        get_json: GetJsonFn | None = None,
    ) -> None:
        self.cache_dir = (cache_dir or default_cache_dir()) / "free_baselines"
        self._get_json = get_json or _urllib_get_json

    def _fetch_cached(
        self, url: str, headers: dict[str, str], use_cache: bool = True
    ) -> tuple[int, Any]:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
        cache_file = self.cache_dir / f"{digest}.json"
        if use_cache and cache_file.exists():
            return 200, json.loads(cache_file.read_text(encoding="utf-8"))
        status, data = self._get_json(url, headers)
        if status == 200 and use_cache:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(data), encoding="utf-8")
        return status, data

    def fetch_github_releases(
        self,
        repo: str,
        *,
        max_releases: int = 20,
        use_cache: bool = True,
    ) -> list[dict[str, Any]]:
        """Return candidate pages from GitHub Releases for ``owner/repo``."""
        if not repo or "/" not in repo:
            return []
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "OpenAdapt-Drift/1.0",
        }
        gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if gh_token:
            headers["Authorization"] = f"Bearer {gh_token}"

        url = f"https://api.github.com/repos/{repo}/releases?per_page={max_releases}"
        status, data = self._fetch_cached(url, headers, use_cache=use_cache)
        if status != 200 or not isinstance(data, list):
            return []

        docs: list[dict[str, Any]] = []
        for rel in data:
            if not isinstance(rel, dict):
                continue
            tag = str(rel.get("tag_name") or "")
            name = str(rel.get("name") or tag)
            body = str(rel.get("body") or "")
            html_url = str(rel.get("html_url") or "")
            published_at = str(rel.get("published_at") or "")
            if not html_url:
                continue
            docs.append(
                {
                    "url": html_url,
                    "title": f"{repo} Release {name}".strip(),
                    "text": f"{name} ({tag})\n{body}",
                    "publishedDate": published_at,
                    "source": "github_releases",
                }
            )
        return docs

    def fetch_pypi_metadata(
        self,
        package: str,
        version: str = "",
        *,
        use_cache: bool = True,
    ) -> list[dict[str, Any]]:
        """Return candidate page from PyPI JSON API for ``package`` (and version)."""
        if not package:
            return []
        headers = {"User-Agent": "OpenAdapt-Drift/1.0", "Accept": "application/json"}
        urls = [f"https://pypi.org/pypi/{package}/json"]
        if version:
            urls.insert(0, f"https://pypi.org/pypi/{package}/{version}/json")

        docs: list[dict[str, Any]] = []
        for url in urls:
            status, data = self._fetch_cached(url, headers, use_cache=use_cache)
            if status != 200 or not isinstance(data, dict):
                continue
            info = data.get("info") or {}
            pkg_ver = str(info.get("version") or version)
            requires_python = str(info.get("requires_python") or "")
            desc = str(info.get("description") or "")
            files = data.get("urls") or []
            filenames = [
                str(f.get("filename", "")) for f in files if isinstance(f, dict)
            ]
            text_parts = [
                f"Package: {package} {pkg_ver}",
                f"Requires-Python: {requires_python}",
                "Distribution files: " + ", ".join(filenames[:30]),
                desc[:4000],
            ]
            docs.append(
                {
                    "url": f"https://pypi.org/project/{package}/{pkg_ver}/",
                    "title": f"PyPI {package} {pkg_ver}",
                    "text": "\n".join(text_parts),
                    "publishedDate": "",
                    "source": "pypi_json",
                }
            )
        return docs

    def retrieve(
        self,
        *,
        github_repo: str = "",
        pypi_package: str = "",
        new_version: str = "",
        use_cache: bool = True,
    ) -> list[dict[str, Any]]:
        """Retrieve combined free GitHub Releases + PyPI docs."""
        docs: list[dict[str, Any]] = []
        if github_repo:
            docs.extend(self.fetch_github_releases(github_repo, use_cache=use_cache))
        if pypi_package:
            docs.extend(
                self.fetch_pypi_metadata(
                    pypi_package, version=new_version, use_cache=use_cache
                )
            )
        return docs
