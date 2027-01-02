#!/usr/bin/env python3
"""Sync custom and upstream proxy rule lists into Clash/ and Loon/.

This script is the single automation entry point for the rule lists in this
repository. It has three jobs:

1. Custom rules: normalize and sort the single hand-maintained CustomRules.list
   file (TYPE,PAYLOAD,TARGET[,no-resolve]), split DIRECT/PROXY entries into
   DirectRule/ProxyRule for both Clash/ and Loon/ (dropping PROCESS-NAME for
   Loon), and collect REJECT entries and entries targeting upstream ruleset
   names (e.g. Copilot, XAI) to merge in step 3.
2. Game rulesets: build the GameDownload / GameStore lists from the upstream
   geosite data, keeping only the domain families each platform uses for
   content delivery or for storefront / account / community traffic.
3. Upstream rulesets: download the rulesets we mirror from
   MetaCubeX/meta-rules-dat (meta branch), append any matching extra rules from
   CustomRules.list, merge bufanche/xiaobaogao (data/src/list.csv) grade-A
   non-Apple domains with CustomRules.list REJECT entries into RejectRule, and
   write them into both Clash/ and Loon/.

Only the Python standard library is used, so the script runs unchanged on a
local machine and in GitHub Actions:

    HTTPS_PROXY=http://127.0.0.1:7890 python3 scripts/sync_rules.py   # local
    python3 scripts/sync_rules.py --only custom                       # local custom only
    python3 scripts/sync_rules.py --dry-run                           # preview changes
    python3 scripts/sync_rules.py                                     # CI

Proxy configuration is picked up automatically from the standard
HTTPS_PROXY / HTTP_PROXY / NO_PROXY environment variables.

Every target file is only rewritten when its rule body (everything except the
"# UPDATED:" line) actually changed, so a scheduled run leaves the working
tree clean when upstream rules are unchanged.
"""

from __future__ import annotations

import argparse
import csv
import io
import ipaddress
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

REPO_ROOT = Path(__file__).resolve().parent.parent
CLASH_DIR = REPO_ROOT / "Clash"
LOON_DIR = REPO_ROOT / "Loon"

UPSTREAM_BASE = "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo"
XIAOBAOGAO_LIST_URL = (
    "https://raw.githubusercontent.com/bufanche/xiaobaogao/main/data/src/list.csv"
)
XIAOBAOGAO_GRADES = frozenset({"A"})
XIAOBAOGAO_EXCLUDED_VENDORS = frozenset({"苹果"})
HTTP_TIMEOUT = 30
HTTP_RETRIES = 3
DEFAULT_WORKERS = 8
USER_AGENT = "Sunhelter-rules-sync/1.0 (+https://github.com/Sunhelter/Sunhelter)"
TIMEZONE_NAME = "Asia/Shanghai"

UPDATED_PREFIX = "# UPDATED:"
EXPECTED_HEADER_PREFIXES = ("# NAME:", "# AUTHOR:", "# REPO:", UPDATED_PREFIX)

DOMAIN_RULE_TYPES = frozenset({"DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD"})
RULE_TYPE_ORDER = (
    "DOMAIN",
    "DOMAIN-KEYWORD",
    "DOMAIN-SUFFIX",
    "IP-CIDR",
    "IP-CIDR6",
    "PROCESS-NAME",
)
RULE_TYPE_RANK = {kind: idx for idx, kind in enumerate(RULE_TYPE_ORDER)}

# Single hand-maintained source file: each rule line specifies its target
# (DIRECT / PROXY / REJECT, or an upstream ruleset name such as Copilot / XAI).
CUSTOM_SOURCE = REPO_ROOT / "CustomRules.list"
CUSTOM_POLICY_TARGETS: dict[str, str] = {
    "DIRECT": "DirectRule",
    "PROXY": "ProxyRule",
    "REJECT": "RejectRule",
}
LOCAL_ONLY_POLICY_RULESETS = ("DirectRule", "ProxyRule")

# Upstream rulesets mirrored into both Clash/ and Loon/.
# name -> tuple of paths relative to UPSTREAM_BASE
UPSTREAM_RULESETS: dict[str, tuple[str, ...]] = {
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

@dataclass(frozen=True)
class CustomRuleEntry:
    """One normalized rule entry read from CustomRules.list."""

    base_rule: str
    target: str
    no_resolve: bool = False

    def format_source_line(self) -> str:
        if self.no_resolve:
            return f"{self.base_rule},{self.target},no-resolve"
        return f"{self.base_rule},{self.target}"

    def format_provider_rule(self) -> str:
        if self.no_resolve:
            return f"{self.base_rule},no-resolve"
        return self.base_rule


@dataclass(frozen=True)
class ParsedCustomRules:
    """Normalized output produced from CustomRules.list."""

    normalized_source_lines: list[str]
    policy_buckets: dict[str, list[str]]
    upstream_extras: dict[str, list[str]]


@dataclass(frozen=True)
class GameRulesetConfig:
    """Configuration for a derived game ruleset."""

    sources: tuple[str, ...]
    families: frozenset[str]
    extra: tuple[str, ...]


# Game rulesets are derived from upstream data instead of being copied
# verbatim. Each entry lists the upstream sources plus the domain families
# that belong to it: a rule is kept when its domain equals a family or is a
# subdomain of one. Hosts added to a known family are picked up on the next
# run; a new family has to be added here. GameStore is built after
# GameDownload and drops rules that GameDownload already covers.
GAME_RULESETS: dict[str, GameRulesetConfig] = {
    "GameDownload": GameRulesetConfig(
        sources=("geosite/category-game-platforms-download.list",),
        families=frozenset(
            {
                # Steam
                "steamcontent.com",
                "steamcontent.tnkjmec.com",
                "steampowered.com",
                "steamstatic.com",
                "steamchina.com",
                "steampipe.akamaized.net",
                "steampipe-kr.akamaized.net",
                "steampipe-partner.akamaized.net",
                "steamcdn-a.akamaihd.net",
                "hwcdn.net",
                "qtlglb.com",
                "8686c.com",
                "clngaa.com",
                "ksyna.com",
                "bscstorage.net",
                "eccdnx.com",
                "pinyuncloud.com",
                "queniujq.cn",
                "pphimalayanrt.com",
                "wmsj.cn",
                "comcast.net",
                "on.net",
                "orcon.co.nz",
                "orcon.net.nz",
                "slingshot.co.nz",
                "webra.ru",
                # PlayStation
                "dl.playstation.net",
                # Xbox
                "xboxlive.com",
                "xboxlive.com.edgesuite.net",
                "xboxlive.cn",
                "xbox.com",
                "delivery.mp.microsoft.com",
                "azureedge.net",
                # Epic
                "epicgames.com",
                "epicgamescdn.com",
                "egdownload.fastly-edge.com",
                "epicgames-download1.akamaized.net",
                # Battle.net
                "blizzard.com",
                "cloudn.co.kr",
                "blzddist1-a.akamaihd.net",
                "blzddist2-a.akamaihd.net",
                "blzddist3-a.akamaihd.net",
                "blzddistkr1-a.akamaihd.net",
                "leihuo.netease.com",
                # Riot
                "riotcdn.net",
                # EA
                "origin.com",
                "origin-a.akamaihd.net",
                "cdn.ea.com",
                "prod.cloudflare.cdn.ea.com",
                # Ubisoft
                "ubi.com",
                "ubionline.com.cn",
                "eo-edgefunctions7.com",
                # GOG
                "gog-cdn-fastly.gog.com",
                "gog-cdn-fastly-cp77.gog.com",
                "gog-cdn.akamaized.net",
                "footprint.net",
                # Bethesda
                "bethesda.net",
            }
        ),
        # Download hosts that upstream does not list: HoYoverse and Kuro
        # launchers plus a few CDN endpoints from the per-platform lists.
        extra=(
            "DOMAIN-KEYWORD,autopatch",
            "DOMAIN,sdk-os-static.mihoyo.com",
            "DOMAIN,hk4e-launcher-static.hoyoverse.com",
            "DOMAIN,hkrpg-launcher-static.hoyoverse.com",
            "DOMAIN,download-porter.hoyoverse.com",
            "DOMAIN,prod-alicdn-gamestarter.kurogame.com",
            "DOMAIN,prod-volcdn-gamestarter.kurogame.net",
            "DOMAIN,sdk-prod-cdn-aws.kurogame-service.com",
            "DOMAIN-SUFFIX,steamcontent.com",
            "DOMAIN-SUFFIX,steamcontent.tnkjmec.com",
            "DOMAIN,cm.steampowered.com",
            "DOMAIN-SUFFIX,content.steampowered.com",
            "DOMAIN-SUFFIX,steamcdn-a.akamaihd.net",
            "DOMAIN-SUFFIX,f3b7q2p3.ssl.hwcdn.net",
            "DOMAIN-SUFFIX,a4e8s8k3.map2.ssl.hwcdn.net",
            "DOMAIN-SUFFIX,steam.apac.qtlglb.com",
            "DOMAIN-SUFFIX,steam.cdn.webra.ru",
            "DOMAIN-SUFFIX,steam.cdn.on.net",
            "DOMAIN-SUFFIX,steam.cdn.orcon.net.nz",
            "DOMAIN-SUFFIX,steam.cdn.slingshot.co.nz",
            "DOMAIN-SUFFIX,dl.steam.ksyna.com",
            "DOMAIN-SUFFIX,st.dl.pinyuncloud.com",
            "DOMAIN-SUFFIX,csgo.wmsj.cn",
            "DOMAIN-SUFFIX,dota2.wmsj.cn",
            "DOMAIN-SUFFIX,wmsjsteam.com",
            "DOMAIN-SUFFIX,steampowered.com.8686c.com",
            "DOMAIN-SUFFIX,steamstatic.com.8686c.com",
            "DOMAIN,d1.xboxlive.com",
            "DOMAIN,packagespc.xboxlive.com",
            "DOMAIN,download.xbox.com",
            "DOMAIN,pf-cdn-content-prod.azureedge.net",
            "DOMAIN-SUFFIX,xboxlive.cn",
            "DOMAIN-SUFFIX,xboxlive.com.edgesuite.net",
            "DOMAIN-SUFFIX,download.xbox.com.edgesuite.net",
            "DOMAIN-SUFFIX,epicgamescdn.com",
            "DOMAIN,blzddist2-a.akamaihd.net",
            "DOMAIN,blzddist3-a.akamaihd.net",
            "DOMAIN-SUFFIX,depot.battle.net",
            "DOMAIN-SUFFIX,riotcdn.net",
            "DOMAIN,download.dm.origin.com",
            "DOMAIN-SUFFIX,cdn.ea.com",
            "DOMAIN,gog-cdn-lumen.secure2.footprint.net",
        ),
    ),
    "GameStore": GameRulesetConfig(
        sources=(
            "geosite/steam.list",
            "geosite/playstation.list",
            "geosite/xbox.list",
            "geosite/epicgames.list",
            "geosite/blizzard.list",
            "geosite/riot.list",
            "geosite/ea.list",
            "geosite/ubisoft.list",
            "geosite/gog.list",
            "geosite/bethesda.list",
            "geosite/hoyoverse.list",
            "geosite/kurogames.list",
        ),
        families=frozenset(
            {
                # Steam
                "steampowered.com",
                "steamcommunity.com",
                "steamstatic.com",
                "steamusercontent.com",
                "steamgames.com",
                "steam-chat.com",
                "steam-api.com",
                "steam.tv",
                "steamdeck.com",
                "steamconnecttest.com",
                "steamstore-a.akamaihd.net",
                "steamcommunity-a.akamaihd.net",
                "steamuserimages-a.akamaihd.net",
                "steamusercontent-a.akamaihd.net",
                "steamvideo-a.akamaihd.net",
                "steambroadcast.akamaized.net",
                "steammobile.akamaized.net",
                "s.team",
                "valvesoftware.com",
                "valve.net",
                "playartifact.com",
                "underlords.com",
                # PlayStation
                "playstation.com",
                "playstation.net",
                "playstationnetwork.com",
                "sonyentertainmentnetwork.com",
                # Xbox
                "xbox.com",
                "xboxlive.com",
                "xboxservices.com",
                "xboxservice.com",
                "xboxgamepass.com",
                "xboxplayanywhere.com",
                "gamepass.com",
                "xboxgamestudios.com",
                "xbx.lv",
                # Epic
                "epicgames.com",
                "epicgames.dev",
                # Battle.net
                "battle.net",
                "blizzard.com",
                "blizzardgearstore.com",
                # Riot
                "riotgames.com",
                "leagueoflegends.com",
                "valorant.com",
                "playvalorant.com",
                # EA
                "ea.com",
                "origin.com",
                "eastore.com",
                # Ubisoft
                "ubisoft.com",
                "uplay.com",
                # GOG
                "gog.com",
                "gogalaxy.com",
                "gog-statics.com",
                "gog-services.com",
                # Bethesda
                "bethesda.net",
                "beth.games",
                "bethsoft.com",
                "bethesdagamestudios.com",
                # HoYoverse
                "hoyoverse.com",
                "hoyolab.com",
                "hoyo.link",
                "n0vadesktop.com",
                "genshinimpact.com",
                "honkaiimpact3.com",
                "honkaistarrail.com",
                "zenlesszonezero.com",
                # Kuro Games
                "kurogames.com",
                "kurogame.com",
                "kurogame-service.com",
                "kurogame.net",
                "kurogame.xyz",
                "kurogames.net",
                "aki-game.net",
                "aki-game2.net",
            }
        ),
        extra=(
            "DOMAIN-SUFFIX,steamstat.us",
            "DOMAIN-SUFFIX,valorant.com",
            "DOMAIN-SUFFIX,xboxservice.com",
            "DOMAIN-SUFFIX,starrails.com",
            "DOMAIN-SUFFIX,themisweeps.com",
            "DOMAIN-SUFFIX,tearsofthemis.com",
            "DOMAIN-SUFFIX,hoyoplay.com",
            "DOMAIN-SUFFIX,kuropage.com",
            "DOMAIN-SUFFIX,carystudio.com",
        ),
    ),
}


def current_timestamp() -> str:
    """Return the current timestamp in Asia/Shanghai (falling back to local time)."""
    try:
        now = datetime.now(ZoneInfo(TIMEZONE_NAME))
    except ZoneInfoNotFoundError:
        now = datetime.now()
    return now.strftime("%Y-%m-%d %H:%M:%S")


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
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        out.append(stripped)
    return out


def compare_body(lines: Iterable[str]) -> list[str]:
    """Return the content that matters for change detection (everything but UPDATED)."""
    return [line for line in lines if not line.startswith(UPDATED_PREFIX)]


def write_if_changed(
    path: Path,
    new_lines: list[str],
    *,
    label: str,
    dry_run: bool = False,
) -> bool:
    """Write new_lines to path unless the body is already identical.

    Returns True when the file was written (or would be written in dry-run mode),
    False when it was left untouched.
    """
    if path.exists():
        old_lines = read_lines(path)
        if compare_body(old_lines) == compare_body(new_lines):
            print(f"unchanged     {label}  ({path.relative_to(REPO_ROOT)})")
            return False
    if dry_run:
        print(f"would update  {label}  ({path.relative_to(REPO_ROOT)})")
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    print(f"updated       {label}  ({path.relative_to(REPO_ROOT)})")
    return True


def write_clash_and_loon(
    name: str,
    rules: Iterable[str],
    updated: str,
    *,
    dry_run: bool = False,
) -> int:
    """Write a canonicalized ruleset to Clash/ and its Loon-compatible subset to Loon/."""
    clash_rules = canonical(rules)
    loon_rules = [rule for rule in clash_rules if not rule.startswith("PROCESS-NAME,")]
    header = build_header(name, updated)
    changed = 0
    if write_if_changed(
        CLASH_DIR / f"{name}.list",
        header + clash_rules,
        label=name,
        dry_run=dry_run,
    ):
        changed += 1
    if write_if_changed(
        LOON_DIR / f"{name}.list",
        header + loon_rules,
        label=name,
        dry_run=dry_run,
    ):
        changed += 1
    return changed


def http_get(url: str) -> str:
    """Download a URL as UTF-8 text, retrying transient errors and failing fast on 4xx."""
    last_error: BaseException | None = None
    for attempt in range(1, HTTP_RETRIES + 1):
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                return response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            # Fail fast on client errors (except 429 Too Many Requests).
            if 400 <= exc.code < 500 and exc.code != 429:
                raise RuntimeError(f"failed to download {url}: HTTP {exc.code} {exc.reason}") from exc
            last_error = exc
        except (urllib.error.URLError, OSError) as exc:
            last_error = exc
        print(
            f"warning: download failed ({attempt}/{HTTP_RETRIES}) {url}: {last_error}",
            file=sys.stderr,
        )
        if attempt < HTTP_RETRIES:
            time.sleep(2 * attempt)
    raise RuntimeError(f"failed to download {url}: {last_error}")


def fetch_all_upstream(
    relative_paths: Iterable[str],
    *,
    max_workers: int = DEFAULT_WORKERS,
) -> dict[str, str]:
    """Concurrently download all unique upstream paths and return a path -> body map."""
    unique_paths = list(dict.fromkeys(relative_paths))
    if not unique_paths:
        return {}
    results: dict[str, str] = {}
    worker_count = max(1, min(max_workers, len(unique_paths)))
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        future_to_path = {
            pool.submit(
                http_get,
                path if path.startswith(("http://", "https://")) else f"{UPSTREAM_BASE}/{path}",
            ): path
            for path in unique_paths
        }
        for future in as_completed(future_to_path):
            path = future_to_path[future]
            results[path] = future.result()
    return results


def split_rule(rule: str) -> tuple[str, str]:
    """Split a Clash rule into its type and value."""
    kind, _, value = rule.partition(",")
    return kind, value


def normalize_rule(rule: str) -> str:
    """Normalize whitespace and lowercase domain values for consistent matching."""
    stripped = rule.strip()
    kind, value = split_rule(stripped)
    if kind in DOMAIN_RULE_TYPES:
        return f"{kind},{value.lower()}"
    return stripped


def domain_ancestors(domain: str) -> Iterator[str]:
    """Yield domain and each of its parent domains from most specific to TLD."""
    parts = domain.split(".")
    for i in range(len(parts)):
        yield ".".join(parts[i:])


def convert_geosite(text: str) -> list[str]:
    """Convert a MetaCubeX geosite .list body into Clash/Loon domain rules."""
    rules: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("+."):
            rules.append(f"DOMAIN-SUFFIX,{line[2:].lower()}")
        elif line.startswith("full:"):
            rules.append(f"DOMAIN,{line[len('full:'):].lower()}")
        elif line.startswith("keyword:"):
            rules.append(f"DOMAIN-KEYWORD,{line[len('keyword:'):].lower()}")
        elif line.startswith("regexp:"):
            # Regex rules are not portable to Clash classical / Loon lists.
            continue
        elif ":" in line and line.split(":", 1)[0].isalpha():
            # Other geosite attributes (e.g. include:) are not supported here.
            print(
                f"warning: skipping unsupported geosite attribute: {line}",
                file=sys.stderr,
            )
            continue
        else:
            rules.append(f"DOMAIN,{line.lower()}")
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


def parse_xiaobaogao_csv(text: str) -> list[str]:
    """Parse bufanche/xiaobaogao list.csv and keep selected grade/vendor domains."""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    required_columns = {"domain", "vendor", "grade"}
    fieldnames = set(reader.fieldnames or ())
    missing = sorted(required_columns - fieldnames)
    if missing:
        raise ValueError(
            f"xiaobaogao list.csv missing required columns: {', '.join(missing)}"
        )
    rules: list[str] = []
    for row in reader:
        grade = (row.get("grade") or "").strip().upper()
        vendor = (row.get("vendor") or "").strip()
        domain = (row.get("domain") or "").strip().lower()
        if not domain:
            continue
        if grade in XIAOBAOGAO_GRADES and vendor not in XIAOBAOGAO_EXCLUDED_VENDORS:
            rules.append(f"DOMAIN-SUFFIX,{domain}")
    if not rules:
        raise ValueError("xiaobaogao list.csv produced 0 rules after filtering")
    return rules


def parse_upstream(relative_path: str, text: str) -> list[str]:
    """Parse an upstream file according to its directory prefix and guard against empty output."""
    if relative_path.startswith("geosite/"):
        rules = convert_geosite(text)
    elif relative_path.startswith("geoip/"):
        rules = convert_geoip(text)
    else:
        raise ValueError(f"unsupported upstream path: {relative_path}")
    if not rules:
        raise ValueError(f"upstream source produced 0 rules: {relative_path}")
    return rules


def dedupe(rules: Iterable[str]) -> list[str]:
    """Keep first occurrence order while removing duplicates."""
    return list(dict.fromkeys(rules))


def rule_sort_key(rule: str) -> tuple:
    """Return the canonical sort key: rule type, then domain labels from the TLD down."""
    kind, value = split_rule(rule)
    rank = RULE_TYPE_RANK.get(kind, len(RULE_TYPE_ORDER))
    if kind in ("IP-CIDR", "IP-CIDR6"):
        try:
            network = ipaddress.ip_network(value.split(",")[0], strict=False)
        except ValueError:
            return (rank, 0, value)
        return (rank, 1, network.version, int(network.network_address), network.prefixlen)
    if kind == "PROCESS-NAME":
        return (rank, 1, value.lower())
    return (rank, 2, tuple(reversed(value.lower().split("."))))


def canonical(rules: Iterable[str]) -> list[str]:
    """Normalize, deduplicate, and sort rules in canonical order."""
    normalized = (normalize_rule(rule) for rule in rules)
    return sorted(dedupe(normalized), key=rule_sort_key)


def in_family(domain: str, families: frozenset[str]) -> bool:
    """Return True when domain equals or is a subdomain of a known family."""
    return any(ancestor in families for ancestor in domain_ancestors(domain.lower()))


def compress(rules: Iterable[str]) -> list[str]:
    """Drop DOMAIN and redundant child DOMAIN-SUFFIX rules covered by a parent DOMAIN-SUFFIX."""
    unique = dedupe(normalize_rule(rule) for rule in rules)
    suffixes = frozenset(
        value for kind, value in map(split_rule, unique) if kind == "DOMAIN-SUFFIX"
    )
    if not suffixes:
        return unique
    kept: list[str] = []
    for rule in unique:
        kind, value = split_rule(rule)
        if kind == "DOMAIN":
            if any(ancestor in suffixes for ancestor in domain_ancestors(value)):
                continue
        elif kind == "DOMAIN-SUFFIX":
            ancestors = domain_ancestors(value)
            next(ancestors, None)  # skip self; only check strictly broader parents
            if any(ancestor in suffixes for ancestor in ancestors):
                continue
        kept.append(rule)
    return kept


def filter_excluded(rules: Iterable[str], excluded: Iterable[str]) -> list[str]:
    """Drop rules that are strictly covered by any rule in excluded.

    - DOMAIN-SUFFIX,x covers DOMAIN,x, DOMAIN,*.x, DOMAIN-SUFFIX,x, DOMAIN-SUFFIX,*.x
    - DOMAIN,x covers only DOMAIN,x (never DOMAIN-SUFFIX,x)
    - DOMAIN-KEYWORD,kw covers any domain/suffix/keyword containing kw
    """
    normalized_excluded = [normalize_rule(rule) for rule in excluded]
    if not normalized_excluded:
        return list(rules)

    excluded_exact = frozenset(normalized_excluded)
    excluded_domains: set[str] = set()
    excluded_suffixes: set[str] = set()
    excluded_keywords: list[str] = []
    for rule in normalized_excluded:
        kind, value = split_rule(rule)
        if kind == "DOMAIN":
            excluded_domains.add(value)
        elif kind == "DOMAIN-SUFFIX":
            excluded_suffixes.add(value)
        elif kind == "DOMAIN-KEYWORD":
            excluded_keywords.append(value)

    kept: list[str] = []
    for raw_rule in rules:
        rule = normalize_rule(raw_rule)
        kind, value = split_rule(rule)
        if kind == "DOMAIN":
            if (
                value in excluded_domains
                or any(a in excluded_suffixes for a in domain_ancestors(value))
                or any(kw in value for kw in excluded_keywords)
            ):
                continue
        elif kind == "DOMAIN-SUFFIX":
            if (
                any(a in excluded_suffixes for a in domain_ancestors(value))
                or any(kw in value for kw in excluded_keywords)
            ):
                continue
        elif kind == "DOMAIN-KEYWORD":
            if any(kw in value for kw in excluded_keywords):
                continue
        elif rule in excluded_exact:
            continue
        kept.append(rule)
    return kept


def build_game_rules(
    name: str,
    cache: dict[str, str],
    excluded: Iterable[str] = (),
) -> list[str]:
    """Build one game ruleset from cached upstream data filtered by domain family."""
    config = GAME_RULESETS[name]
    rules: list[str] = []
    for relative_path in config.sources:
        if not relative_path.startswith("geosite/"):
            raise ValueError(f"unsupported upstream path: {relative_path}")
        rules.extend(parse_upstream(relative_path, cache[relative_path]))

    kept = [
        rule
        for rule in rules
        if split_rule(rule)[0] == "DOMAIN-KEYWORD"
        or in_family(split_rule(rule)[1], config.families)
    ]
    kept.extend(config.extra)
    kept = filter_excluded(kept, excluded)
    return canonical(compress(kept))


def parse_custom_source(source: Path = CUSTOM_SOURCE) -> ParsedCustomRules:
    """Parse, validate, deduplicate, and canonically sort CustomRules.list."""
    if not source.is_file():
        raise FileNotFoundError(f"missing custom rule source: {source}")
    lines = read_lines(source)
    header = lines[:4]
    if len(header) != 4 or any(
        not line.startswith(prefix)
        for line, prefix in zip(header, EXPECTED_HEADER_PREFIXES)
    ):
        raise ValueError(f"invalid 4-line header in {source}")

    policy_target_map = {policy.lower(): policy for policy in CUSTOM_POLICY_TARGETS}
    upstream_target_map = {name.lower(): name for name in UPSTREAM_RULESETS}
    seen_targets: dict[str, str] = {}
    seen_entries: dict[tuple[str, str], CustomRuleEntry] = {}

    for line_no, raw_line in enumerate(lines[4:], start=5):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = [part.strip() for part in stripped.split(",")]
        if len(parts) not in (3, 4):
            raise ValueError(
                f"invalid custom rule at {source.name}:{line_no}: {raw_line!r} "
                "(expected TYPE,PAYLOAD,TARGET[,no-resolve])"
            )
        kind = parts[0].upper()
        if kind not in RULE_TYPE_RANK:
            raise ValueError(
                f"unsupported rule type {kind!r} at {source.name}:{line_no}"
            )
        payload = parts[1]
        if not payload:
            raise ValueError(f"empty rule payload at {source.name}:{line_no}")

        no_resolve = False
        if len(parts) == 3:
            target_raw = parts[2]
        elif parts[3].lower() == "no-resolve":
            target_raw = parts[2]
            no_resolve = True
        elif parts[2].lower() == "no-resolve":
            target_raw = parts[3]
            no_resolve = True
        else:
            raise ValueError(
                f"unsupported option at {source.name}:{line_no}: {raw_line!r}"
            )

        if no_resolve and kind not in ("IP-CIDR", "IP-CIDR6"):
            raise ValueError(
                f"no-resolve is only valid for IP-CIDR/IP-CIDR6 at {source.name}:{line_no}"
            )

        target_key = target_raw.lower()
        if target_key in policy_target_map:
            target = policy_target_map[target_key]
        elif target_key in upstream_target_map:
            target = upstream_target_map[target_key]
        else:
            valid = sorted(list(CUSTOM_POLICY_TARGETS) + list(UPSTREAM_RULESETS))
            raise ValueError(
                f"unknown target {target_raw!r} at {source.name}:{line_no} "
                f"(valid: {', '.join(valid)})"
            )

        base_rule = normalize_rule(f"{kind},{payload}")
        prev_target = seen_targets.get(base_rule)
        if prev_target is not None and prev_target != target:
            raise ValueError(
                f"conflicting targets for {base_rule!r} at {source.name}:{line_no}: "
                f"{prev_target} vs {target}"
            )
        seen_targets[base_rule] = target

        key = (base_rule, target)
        prev_entry = seen_entries.get(key)
        if prev_entry is not None and prev_entry.no_resolve != no_resolve:
            raise ValueError(
                f"conflicting no-resolve flag for {base_rule!r} ({target}) "
                f"at {source.name}:{line_no}"
            )
        seen_entries[key] = CustomRuleEntry(
            base_rule=base_rule,
            target=target,
            no_resolve=no_resolve,
        )

    sorted_entries = sorted(
        seen_entries.values(),
        key=lambda item: (rule_sort_key(item.base_rule), item.target.lower()),
    )
    policy_buckets: dict[str, list[str]] = {
        name: [] for name in CUSTOM_POLICY_TARGETS.values()
    }
    upstream_extras: dict[str, list[str]] = {name: [] for name in UPSTREAM_RULESETS}
    for entry in sorted_entries:
        if entry.target in CUSTOM_POLICY_TARGETS:
            policy_buckets[CUSTOM_POLICY_TARGETS[entry.target]].append(
                entry.format_provider_rule()
            )
        else:
            upstream_extras[entry.target].append(entry.format_provider_rule())

    return ParsedCustomRules(
        normalized_source_lines=[e.format_source_line() for e in sorted_entries],
        policy_buckets=policy_buckets,
        upstream_extras=upstream_extras,
    )


def sync_custom_rules(
    updated: str,
    parsed: ParsedCustomRules,
    *,
    dry_run: bool = False,
) -> int:
    """Normalize CustomRules.list and split policy entries into Clash/ and Loon/."""
    changed = 0
    if write_if_changed(
        CUSTOM_SOURCE,
        build_header("CustomRules", updated) + parsed.normalized_source_lines,
        label="CustomRules",
        dry_run=dry_run,
    ):
        changed += 1
    for ruleset_name in LOCAL_ONLY_POLICY_RULESETS:
        changed += write_clash_and_loon(
            ruleset_name,
            parsed.policy_buckets[ruleset_name],
            updated,
            dry_run=dry_run,
        )
    return changed


def sync_game_rulesets(
    updated: str,
    cache: dict[str, str],
    *,
    dry_run: bool = False,
) -> int:
    """Rebuild the game rulesets and write them into Clash/ and Loon/."""
    changed = 0
    download = build_game_rules("GameDownload", cache)
    store = build_game_rules("GameStore", cache, excluded=download)
    for name, rules in (("GameDownload", download), ("GameStore", store)):
        changed += write_clash_and_loon(name, rules, updated, dry_run=dry_run)
    return changed


def sync_upstream_rulesets(
    updated: str,
    cache: dict[str, str],
    upstream_extras: dict[str, list[str]],
    reject_extras: Sequence[str] = (),
    *,
    dry_run: bool = False,
) -> int:
    """Write upstream MetaCubeX mirrors, RejectRule, and CustomRules extras into Clash/ and Loon/."""
    changed = 0
    for name, sources in UPSTREAM_RULESETS.items():
        rules: list[str] = []
        for relative_path in sources:
            rules.extend(parse_upstream(relative_path, cache[relative_path]))
        rules.extend(upstream_extras.get(name, ()))
        changed += write_clash_and_loon(name, rules, updated, dry_run=dry_run)
    reject_rules = parse_xiaobaogao_csv(cache[XIAOBAOGAO_LIST_URL])
    reject_rules.extend(reject_extras)
    changed += write_clash_and_loon(
        "RejectRule",
        compress(reject_rules),
        updated,
        dry_run=dry_run,
    )
    return changed


def collect_required_upstream_paths(targets: frozenset[str]) -> list[str]:
    """Return all upstream relative paths required for the selected sync targets."""
    paths: list[str] = []
    if "game" in targets:
        for config in GAME_RULESETS.values():
            paths.extend(config.sources)
    if "upstream" in targets:
        for sources in UPSTREAM_RULESETS.values():
            paths.extend(sources)
        paths.append(XIAOBAOGAO_LIST_URL)
    return paths


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse optional CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Sync Clash/ and Loon/ proxy rule lists.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check for changes without writing any files.",
    )
    parser.add_argument(
        "--only",
        nargs="+",
        choices=("custom", "game", "upstream"),
        help="Run only the selected sync stage(s) (default: all).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=f"Max concurrent upstream downloads (default: {DEFAULT_WORKERS}).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    targets = frozenset(args.only) if args.only else frozenset({"custom", "game", "upstream"})
    updated = current_timestamp()
    mode = " [dry-run]" if args.dry_run else ""
    print(f"run at {updated} ({TIMEZONE_NAME}){mode}")

    try:
        parsed_custom = (
            parse_custom_source()
            if ("custom" in targets or "upstream" in targets)
            else None
        )
        cache = fetch_all_upstream(
            collect_required_upstream_paths(targets),
            max_workers=args.workers,
        )
        changed = 0
        if "custom" in targets:
            assert parsed_custom is not None
            changed += sync_custom_rules(updated, parsed_custom, dry_run=args.dry_run)
        if "game" in targets:
            changed += sync_game_rulesets(updated, cache, dry_run=args.dry_run)
        if "upstream" in targets:
            assert parsed_custom is not None
            changed += sync_upstream_rulesets(
                updated,
                cache,
                parsed_custom.upstream_extras,
                reject_extras=parsed_custom.policy_buckets["RejectRule"],
                dry_run=args.dry_run,
            )
    except Exception as exc:  # noqa: BLE001 - surface any failure to CI logs
        print(f"error: {exc}", file=sys.stderr)
        return 1

    verb = "would be updated" if args.dry_run else "updated"
    print(f"done: {changed} file(s) {verb}")
    return 0


if __name__ == "__main__":
    sys.exit(main())