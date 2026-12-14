"""In-app release update checker via GitHub Releases API with fnpack.json fallback and 6h cache."""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any

GITHUB_RELEASE_API = "https://api.github.com/repos/huijiangyuan/fnos-usb-camera/releases/latest"
FNPACK_INDEX_URL = "https://raw.githubusercontent.com/huijiangyuan/fnos-usb-camera/main/fnpack.json"
DEFAULT_RELEASE_PAGE = "https://github.com/huijiangyuan/fnos-usb-camera/releases"

_SEMVER_RE = re.compile(r"^[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def parse_semver(version_str: str) -> tuple[int, ...]:
    """Parse semantic version string like 'v2.4.1' into integer tuple (2, 4, 1)."""
    clean = str(version_str or "").strip()
    match = _SEMVER_RE.match(clean)
    if not match:
        return (0, 0, 0)
    return tuple(int(g or 0) for g in match.groups())


def is_newer_version(latest: str, current: str) -> bool:
    """Return True if latest semver is strictly higher than current semver."""
    if not str(latest or "").strip():
        return False
    a = parse_semver(latest)
    b = parse_semver(current)
    max_len = max(len(a), len(b))
    a_pad = a + (0,) * (max_len - len(a))
    b_pad = b + (0,) * (max_len - len(b))
    return a_pad > b_pad


class UpdateChecker:
    """Thread-safe release checker with dual-source fallback and TTL cache."""

    def __init__(
        self,
        current_version: str,
        cache_ttl_sec: float = 21600.0,
        error_ttl_sec: float = 60.0,
        timeout: float = 6.0,
    ) -> None:
        self.current_version = str(current_version or "0.0.0").lstrip("vV")
        self._cache_ttl_sec = max(10.0, float(cache_ttl_sec))
        self._error_ttl_sec = max(5.0, float(error_ttl_sec))
        self._timeout = max(1.0, float(timeout))
        self._lock = threading.Lock()
        self._cache: dict[str, Any] | None = None
        self._cache_ts: float = 0.0

    def _fetch_json(self, url: str, accept: str = "application/json") -> dict[str, Any]:
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Accept": accept,
                "User-Agent": f"fnos-usb-camera/{self.current_version}",
            },
        )
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("远端响应格式非 JSON 对象")
            return parsed

    def _fetch_from_github_release(self) -> dict[str, Any]:
        data = self._fetch_json(GITHUB_RELEASE_API, accept="application/vnd.github+json")
        tag = str(data.get("tag_name") or data.get("name") or "").strip()
        latest = tag.lstrip("vV")
        if not latest or parse_semver(latest) == (0, 0, 0):
            raise ValueError("GitHub Release 未返回有效版本号")
        download_url = ""
        for asset in data.get("assets") or []:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "").lower()
            if name.endswith(".fpk") and asset.get("browser_download_url"):
                download_url = str(asset["browser_download_url"])
                break
        return {
            "latest_version": latest,
            "release_url": str(data.get("html_url") or f"{DEFAULT_RELEASE_PAGE}/tag/v{latest}"),
            "download_url": download_url,
            "changelog": str(data.get("body") or "").strip()[:1200],
            "published_at": str(data.get("published_at") or "").strip(),
            "source": "github_release",
        }

    def _fetch_from_fnpack_json(self) -> dict[str, Any]:
        data = self._fetch_json(FNPACK_INDEX_URL)
        releases = ((data.get("apps") or {}).get("usb-camera") or {}).get("releases") or {}
        if not isinstance(releases, dict) or not releases:
            raise ValueError("fnpack.json 未包含可用发布条目")
        best_ver, best_meta = max(
            ((str(ver).lstrip("vV"), meta) for ver, meta in releases.items() if isinstance(meta, dict)),
            key=lambda item: parse_semver(item[0]),
        )
        if not best_ver or parse_semver(best_ver) == (0, 0, 0):
            raise ValueError("fnpack.json 版本格式无效")
        pkg_all = ((best_meta.get("packages") or {}).get("all") or {})
        return {
            "latest_version": best_ver,
            "release_url": f"{DEFAULT_RELEASE_PAGE}/tag/v{best_ver}",
            "download_url": str(pkg_all.get("download_url") or ""),
            "changelog": str(best_meta.get("changelog") or "").strip()[:1200],
            "published_at": str(best_meta.get("updated_at") or "").strip(),
            "source": "fnpack_json",
        }

    def check(self, force: bool = False) -> dict[str, Any]:
        """Check for newer releases with GitHub API primary and fnpack.json fallback."""
        now_mono = time.monotonic()
        with self._lock:
            if not force and self._cache is not None:
                ttl = self._error_ttl_sec if self._cache.get("error") else self._cache_ttl_sec
                if (now_mono - self._cache_ts) < ttl:
                    return {**self._cache, "cached": True}

        info: dict[str, Any] | None = None
        errors: list[str] = []
        for fetcher in (self._fetch_from_github_release, self._fetch_from_fnpack_json):
            try:
                info = fetcher()
                break
            except urllib.error.HTTPError as exc:
                errors.append(f"HTTP {exc.code}")
            except urllib.error.URLError as exc:
                errors.append(str(exc.reason))
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                errors.append(str(exc))

        now_wall = int(time.time())
        if info is None:
            payload: dict[str, Any] = {
                "ok": True,
                "current_version": self.current_version,
                "latest_version": "",
                "has_update": False,
                "release_url": DEFAULT_RELEASE_PAGE,
                "download_url": "",
                "changelog": "",
                "published_at": "",
                "source": "",
                "checked_at": now_wall,
                "cached": False,
                "error": f"检查更新失败：{'；'.join(errors) or '网络不可达'}"[:200],
            }
        else:
            latest = info["latest_version"]
            payload = {
                "ok": True,
                "current_version": self.current_version,
                "latest_version": latest,
                "has_update": is_newer_version(latest, self.current_version),
                "release_url": info["release_url"],
                "download_url": info["download_url"],
                "changelog": info["changelog"],
                "published_at": info["published_at"],
                "source": info["source"],
                "checked_at": now_wall,
                "cached": False,
                "error": "",
            }

        with self._lock:
            self._cache = dict(payload)
            self._cache_ts = time.monotonic()
        return payload
