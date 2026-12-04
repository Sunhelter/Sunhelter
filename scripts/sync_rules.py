#!/usr/bin/env python3
"""Sync proxy rule lists into the Loon/ directory and refresh upstream rulesets.

This script is the single automation entry point for the rule lists in this
repository. It has two jobs:

1. Custom rules: mirror the hand-maintained files under Clash/ into Loon/,
   dropping rule types that Loon does not support (PROCESS-NAME).
2. Upstream rulesets: download the rulesets we mirror from
   MetaCubeX/meta-rules-dat (meta branch) and write them into both Clash/
   and Loon/.

Only the Python standard library is used, so the script runs unchanged on a
local machine and in GitHub Actions:

    HTTPS_PROXY=http://127.0.0.1:7890 python3 scripts/sync_rules.py   # local
    python3 scripts/sync_rules.py                                     # CI

Proxy configuration is picked up automatically from the standard
HTTPS_PROXY / HTTP_PROXY / NO_PROXY environment variables.

Every target file is only rewritten when its rule body (everything except the
"# UPDATED:" line) actually changed, so a scheduled run leaves the working
tree clean when upstream rules are unchanged.
"""

from __future__ import annotations

import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CLASH_DIR = REPO_ROOT / "Clash"
LOON_DIR = REPO_ROOT / "Loon"

UPSTREAM_BASE = "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo"
HTTP_TIMEOUT = 30
HTTP_RETRIES = 3
USER_AGENT = "Sunhelter-rules-sync/1.0 (+https://github.com/Sunhelter/Sunhelter)"

# Hand-maintained lists: Clash/ is the source of truth, Loon/ is generated.
CUSTOM_RULES = (
    "DirectRule",
    "ProxyRule",
    "RejectRule",
    "GameDownload",
    "GameStore",
)

# Upstream rulesets mirrored into both Clash/ and Loon/.
# name -> list of paths relative to UPSTREAM_BASE
UPSTREAM_RULESETS = {
    "YouTube": ("geosite/youtube.list",),
    "Gemini": ("geosite/google-gemini.list",),
    "Google": ("geosite/google.list",),
    "Twitter": ("geosite/twitter.list", "geoip/twitter.list"),
    "XAI": ("geosite/xai.list",),
    "OpenAI": ("geosite/openai.list",),
    "Claude": ("geosite/anthropic.list",),
    "Microsoft": ("geosite/microsoft.list",),
    "GitHub": ("geosite/github.list",),
    "Copilot": ("geosite/github-copilot.list",),
    "OneDrive": ("geosite/onedrive.list",),
    "PayPal": ("geosite/paypal.list",),
    "Apple": ("geosite/apple.list",),
    "PT": ("geosite/tracker.list",),
}

# Rules added on top of the upstream lists above. Only needed for rule sets
# that have no complete upstream list of their own: Microsoft Copilot ships
# without a geosite list, and its domains are combined with the upstream
# GitHub Copilot list here so that a single Copilot rule set covers both
# products (route it before the Microsoft / GitHub providers to give Copilot
# its own policy).
EXTRA_RULES: dict[str, tuple[str, ...]] = {
    "Copilot": (
        "DOMAIN-SUFFIX,copilot-stg.com",
        "DOMAIN-SUFFIX,copilot.com",
        "DOMAIN-SUFFIX,copilot.microsoft.com",
    ),
}

UPDATED_PREFIX = "# UPDATED:"


def build_header(name: str, updated: str) -> list[str]:
    """Return the standard 4-line file header."""
    return [
        f"# NAME: {name}",
        "# AUTHOR: Sunhelter",
        "# REPO: https://github.com/Sunhelter/Sunhelter",
        f"{UPDATED_PREFIX} {updated}",
    ]


def read_lines(path: Path) -> list[str]:
    """Read a text file as a list of lines (trailing newline removed)."""
    return path.read_text(encoding="utf-8").splitlines()


def rules_without_blanks(lines: Iterable[str]) -> list[str]:
    """Drop blank lines and comment lines."""
    out = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        out.append(stripped)
    return out


def compare_body(lines: Iterable[str]) -> list[str]:
    """Return the content that matters for change detection (everything but UPDATED)."""
    return [line for line in lines if not line.startswith(UPDATED_PREFIX)]


def write_if_changed(path: Path, new_lines: list[str], *, label: str) -> bool:
    """Write new_lines to path unless the body is already identical.

    Returns True when the file was written, False when it was left untouched.
    """
    if path.exists():
        old_lines = read_lines(path)
        if compare_body(old_lines) == compare_body(new_lines):
            print(f"unchanged  {label}  ({path.relative_to(REPO_ROOT)})")
            return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    print(f"updated    {label}  ({path.relative_to(REPO_ROOT)})")
    return True


def http_get(url: str) -> str:
    """Download a URL as UTF-8 text, with a few retries."""
    last_error: BaseException | None = None
    for attempt in range(1, HTTP_RETRIES + 1):
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                return response.read().decode("utf-8")
        except (urllib.error.URLError, OSError) as exc:
            last_error = exc
            print(
                f"warning: download failed ({attempt}/{HTTP_RETRIES}) {url}: {exc}",
                file=sys.stderr,
            )
            if attempt < HTTP_RETRIES:
                time.sleep(2 * attempt)
    raise RuntimeError(f"failed to download {url}: {last_error}")


def convert_geosite(text: str) -> list[str]:
    """Convert a MetaCubeX geosite .list body into Clash/Loon domain rules."""
    rules: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("+."):
            rules.append(f"DOMAIN-SUFFIX,{line[2:]}")
        elif line.startswith("full:"):
            rules.append(f"DOMAIN,{line[len('full:'):]}")
        elif line.startswith("keyword:"):
            rules.append(f"DOMAIN-KEYWORD,{line[len('keyword:'):]}")
        elif line.startswith("regexp:"):
            # Regex rules are not portable to Clash classical / Loon lists.
            continue
        elif ":" in line and line.split(":", 1)[0].isalpha():
            # Other geosite attributes (e.g. include:) are not supported here.
            print(f"warning: skipping unsupported geosite attribute: {line}", file=sys.stderr)
            continue
        else:
            rules.append(f"DOMAIN,{line}")
    return rules


def convert_geoip(text: str) -> list[str]:
    """Convert a MetaCubeX geoip .list body into Clash/Loon CIDR rules."""
    rules: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line:
            rules.append(f"IP-CIDR6,{line},no-resolve")
        else:
            rules.append(f"IP-CIDR,{line},no-resolve")
    return rules


def dedupe(rules: Iterable[str]) -> list[str]:
    """Keep first occurrence order while removing duplicates."""
    return list(dict.fromkeys(rules))


def sync_custom_rules() -> int:
    """Mirror Clash/<name>.list into Loon/<name>.list, dropping PROCESS-NAME rules."""
    changed = 0
    for name in CUSTOM_RULES:
        source = CLASH_DIR / f"{name}.list"
        if not source.is_file():
            raise FileNotFoundError(f"missing custom rule source: {source}")
        lines = read_lines(source)
        header = lines[:4]
        expected = ("# NAME:", "# AUTHOR:", "# REPO:", UPDATED_PREFIX)
        if len(header) != 4 or any(
            not line.startswith(prefix) for line, prefix in zip(header, expected)
        ):
            raise ValueError(f"invalid 4-line header in {source}")
        rules = [
            line
            for line in rules_without_blanks(lines[4:])
            if not line.startswith("PROCESS-NAME,")
        ]
        target_lines = dedupe(header + rules)
        if write_if_changed(LOON_DIR / f"{name}.list", target_lines, label=name):
            changed += 1
    return changed


def sync_upstream_rulesets(updated: str) -> int:
    """Download the mirrors from MetaCubeX and write them into Clash/ and Loon/."""
    changed = 0
    for name, sources in UPSTREAM_RULESETS.items():
        rules: list[str] = []
        for relative_path in sources:
            url = f"{UPSTREAM_BASE}/{relative_path}"
            text = http_get(url)
            if relative_path.startswith("geosite/"):
                rules.extend(convert_geosite(text))
            elif relative_path.startswith("geoip/"):
                rules.extend(convert_geoip(text))
            else:
                raise ValueError(f"unsupported upstream path: {relative_path}")
        rules = dedupe(rules)
        rules.extend(rule for rule in EXTRA_RULES.get(name, ()) if rule not in rules)
        header = build_header(name, updated)
        for target_dir in (CLASH_DIR, LOON_DIR):
            loon_rules = [
                rule for rule in rules if not rule.startswith("PROCESS-NAME,")
            ]
            if write_if_changed(
                target_dir / f"{name}.list", header + loon_rules, label=name
            ):
                changed += 1
    return changed


def main() -> int:
    updated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"run at {updated} (local time)")
    try:
        changed = sync_custom_rules()
        changed += sync_upstream_rulesets(updated)
    except Exception as exc:  # noqa: BLE001 - surface any failure to CI logs
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"done: {changed} file(s) updated")
    return 0


if __name__ == "__main__":
    sys.exit(main())
