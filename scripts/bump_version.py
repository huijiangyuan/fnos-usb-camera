#!/usr/bin/env python3
"""Check or synchronize application version strings across manifest, backend, frontend, and README."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")

MANIFEST_PATH = ROOT / "usb-camera" / "manifest"
MAIN_PY_PATH = ROOT / "usb-camera" / "app" / "server" / "main.py"
AGENT_PY_PATH = ROOT / "usb-camera" / "app" / "server" / "agent_manager.py"
INDEX_HTML_PATH = ROOT / "usb-camera" / "app" / "www" / "index.html"
LIVE_JS_PATH = ROOT / "usb-camera" / "app" / "www" / "js" / "live.js"
README_PATH = ROOT / "README.md"


def read_manifest_version() -> str:
    txt = MANIFEST_PATH.read_text(encoding="utf-8")
    m = re.search(r"^version\s*=\s*(\S+)\s*$", txt, re.M)
    if not m:
        raise RuntimeError(f"Cannot find version= in {MANIFEST_PATH}")
    return m.group(1).strip()


def check_versions() -> list[str]:
    expected = read_manifest_version()
    errors: list[str] = []

    checks: list[tuple[Path, str, int | None]] = [
        (MAIN_PY_PATH, r'^APP_VERSION\s*=\s*"([^"]+)"', 1),
        (AGENT_PY_PATH, r'"serverInfo":\s*\{"name":\s*"fnos-usb-camera",\s*"version":\s*"([^"]+)"\}', 1),
        (AGENT_PY_PATH, r'"title":\s*"fnOS USB Camera Agent API",\s*\n\s*"version":\s*"([^"]+)"', 1),
        (INDEX_HTML_PATH, r'styles\.css\?v=([^"]+)"', 1),
        (INDEX_HTML_PATH, r'app\.js\?v=([^"]+)"', 1),
        (INDEX_HTML_PATH, r'id="railVersion"[^>]*>v([^<]+)<', 1),
        (INDEX_HTML_PATH, r'id="mobileVerBadge"[^>]*>v([^<]+)<', 1),
        (INDEX_HTML_PATH, r'id="aboutVersion">v([^<]+)<', 1),
        (LIVE_JS_PATH, r'data\.version\s*\|\|\s*"([^"]+)"', 3),
    ]

    for path, pat, expected_count in checks:
        txt = path.read_text(encoding="utf-8")
        found = re.findall(pat, txt, re.M)
        rel = path.relative_to(ROOT)
        if expected_count is not None and len(found) != expected_count:
            errors.append(f"{rel}: pattern `{pat}` matched {len(found)} time(s), expected {expected_count}")
            continue
        for v in found:
            if v != expected:
                errors.append(f"{rel}: found version {v!r}, expected {expected!r} (from usb-camera/manifest)")
    return errors


def bump_versions(new_ver: str, dry_run: bool = False) -> list[str]:
    if not SEMVER_RE.match(new_ver):
        raise ValueError(f"Invalid version format: {new_ver!r} (expected e.g. 2.6.0)")

    replacements: list[tuple[Path, list[tuple[str, str]]]] = [
        (
            MANIFEST_PATH,
            [(r"^(version\s*=\s*)\S+(\s*)$", rf"\g<1>{new_ver}\g<2>")],
        ),
        (
            MAIN_PY_PATH,
            [(r'^(APP_VERSION\s*=\s*")[^"]+(")', rf"\g<1>{new_ver}\g<2>")],
        ),
        (
            AGENT_PY_PATH,
            [
                (r'("serverInfo":\s*\{"name":\s*"fnos-usb-camera",\s*"version":\s*")[^"]+("\})', rf"\g<1>{new_ver}\g<2>"),
                (r'("title":\s*"fnOS USB Camera Agent API",\s*\n\s*"version":\s*")[^"]+(")', rf"\g<1>{new_ver}\g<2>"),
            ],
        ),
        (
            INDEX_HTML_PATH,
            [
                (r'(styles\.css\?v=)[^"]+(")', rf"\g<1>{new_ver}\g<2>"),
                (r'(app\.js\?v=)[^"]+(")', rf"\g<1>{new_ver}\g<2>"),
                (r'(id="railVersion"[^>]*>v)[^<]+(<)', rf"\g<1>{new_ver}\g<2>"),
                (r'(id="mobileVerBadge"[^>]*>v)[^<]+(<)', rf"\g<1>{new_ver}\g<2>"),
                (r'(id="aboutVersion">v)[^<]+(<)', rf"\g<1>{new_ver}\g<2>"),
            ],
        ),
        (
            LIVE_JS_PATH,
            [(r'(data\.version\s*\|\|\s*")[^"]+(")', rf"\g<1>{new_ver}\g<2>")],
        ),
        (
            README_PATH,
            [(r"(当前最新版为\s*\*\*`v)[^`]+(`\*\*)", rf"\g<1>{new_ver}\g<2>")],
        ),
    ]

    touched: list[str] = []
    for path, rules in replacements:
        orig = path.read_text(encoding="utf-8")
        cur = orig
        for pat, rep in rules:
            cur, cnt = re.subn(pat, rep, cur, flags=re.M)
            if cnt == 0:
                raise RuntimeError(f"Failed to match `{pat}` in {path.relative_to(ROOT)}")
        if cur != orig:
            if not dry_run:
                path.write_text(cur, encoding="utf-8")
            touched.append(str(path.relative_to(ROOT)))
    return touched


def main() -> int:
    parser = argparse.ArgumentParser(description="Check or bump fnos-usb-camera version across all sync points.")
    parser.add_argument("version", nargs="?", help="New version to set (e.g. 2.6.0). Omit with --check to verify.")
    parser.add_argument("--check", action="store_true", help="Verify all code/manifest version strings match.")
    parser.add_argument("--dry-run", action="store_true", help="Preview files that would change without writing.")
    args = parser.parse_args()

    if args.check or not args.version:
        ver = read_manifest_version()
        errs = check_versions()
        if errs:
            print(f"Version check FAILED (manifest={ver}):", file=sys.stderr)
            for e in errs:
                print(f"  - {e}", file=sys.stderr)
            return 1
        print(f"Version check OK: all sync points match {ver}")
        return 0

    touched = bump_versions(args.version.lstrip("v"), dry_run=args.dry_run)
    action = "Would update" if args.dry_run else "Updated"
    print(f"{action} version to {args.version.lstrip('v')} ({len(touched)} file(s)):")
    for f in touched:
        print(f"  - {f}")
    if not args.dry_run:
        errs = check_versions()
        if errs:
            print("Post-bump check FAILED:", file=sys.stderr)
            for e in errs:
                print(f"  - {e}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
