#!/usr/bin/env python3
"""Sync proxy rule lists into the Loon/ directory and refresh upstream rulesets.

This script is the single automation entry point for the rule lists in this
repository. It has three jobs:

1. Custom rules: mirror the hand-maintained files under Clash/ into Loon/,
   dropping rule types that Loon does not support (PROCESS-NAME).
2. Game rulesets: build the GameDownload / GameStore lists from the upstream
   geosite data, keeping only the domain families each platform uses for
   content delivery or for storefront / account / community traffic.
3. Upstream rulesets: download the rulesets we mirror from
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

import ipaddress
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
CUSTOM_RULES = ("DirectRule", "ProxyRule", "RejectRule")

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

# Game rulesets are derived from upstream data instead of being copied
# verbatim. Each entry lists the upstream sources plus the domain families
# that belong to it: a rule is kept when its domain equals a family or is a
# subdomain of one. Hosts added to a known family are picked up on the next
# run; a new family has to be added here. GameStore is built after
# GameDownload and drops rules that GameDownload already contains.
GAME_RULESETS: dict[str, dict[str, object]] = {
    "GameDownload": {
        "sources": ("geosite/category-game-platforms-download.list",),
        "families": (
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
        ),
        # Download hosts that upstream does not list: HoYoverse and Kuro
        # launchers plus a few CDN endpoints from the per-platform lists.
        "extra": (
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
    },
    "GameStore": {
        "sources": (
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
        "families": (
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
            "xboxservice.com",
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
        ),
        "extra": (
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
    },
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


RULE_TYPE_ORDER = (
    "DOMAIN",
    "DOMAIN-KEYWORD",
    "DOMAIN-SUFFIX",
    "IP-CIDR",
    "IP-CIDR6",
    "PROCESS-NAME",
)


def rule_sort_key(rule: str) -> tuple:
    """Return the canonical sort key: rule type, then domain labels from the TLD down."""
    kind, value = split_rule(rule)
    rank = (
        RULE_TYPE_ORDER.index(kind)
        if kind in RULE_TYPE_ORDER
        else len(RULE_TYPE_ORDER)
    )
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
    """Return the rules in the fixed order: type, base domain, then subdomains."""
    return sorted(dedupe(rules), key=rule_sort_key)


def in_family(domain: str, families: Iterable[str]) -> bool:
    """Return True when domain equals or is a subdomain of a known family."""
    return any(domain == family or domain.endswith("." + family) for family in families)


def split_rule(rule: str) -> tuple[str, str]:
    """Split a Clash rule into its type and value."""
    kind, _, value = rule.partition(",")
    return kind, value


def covers(rule: str, domain: str) -> bool:
    """Return True when rule matches domain."""
    kind, value = split_rule(rule)
    if kind == "DOMAIN-SUFFIX":
        return domain == value or domain.endswith("." + value)
    if kind == "DOMAIN":
        return domain == value
    return False


def compress(rules: Iterable[str]) -> list[str]:
    """Drop rules already covered by a DOMAIN-SUFFIX rule in the same set."""
    unique = dedupe(rules)
    suffixes = [value for kind, value in map(split_rule, unique) if kind == "DOMAIN-SUFFIX"]
    kept: list[str] = []
    for rule in unique:
        kind, value = split_rule(rule)
        if kind == "DOMAIN" and any(
            value == suffix or value.endswith("." + suffix) for suffix in suffixes
        ):
            continue
        kept.append(rule)
    return kept


def build_game_rules(name: str, excluded: frozenset[str] = frozenset()) -> list[str]:
    """Build one game ruleset from upstream data filtered by domain family."""
    config = GAME_RULESETS[name]
    rules: list[str] = []
    for relative_path in config["sources"]:
        if not relative_path.startswith("geosite/"):
            raise ValueError(f"unsupported upstream path: {relative_path}")
        rules.extend(convert_geosite(http_get(f"{UPSTREAM_BASE}/{relative_path}")))
    families = config["families"]
    kept = [
        rule
        for rule in dedupe(rules)
        if split_rule(rule)[0] == "DOMAIN-KEYWORD"
        or in_family(split_rule(rule)[1], families)
    ]
    kept.extend(rule for rule in config["extra"] if rule not in kept)
    kept = [
        rule
        for rule in kept
        if not any(covers(excluded_rule, split_rule(rule)[1]) for excluded_rule in excluded)
    ]

    return canonical(compress(kept))


def sync_game_rulesets(updated: str) -> int:
    """Rebuild the game rulesets and write them into Clash/ and Loon/."""
    changed = 0
    download = build_game_rules("GameDownload")
    rulesets = (
        ("GameDownload", download),
        ("GameStore", build_game_rules("GameStore", frozenset(download))),
    )
    for name, rules in rulesets:
        for target_dir in (CLASH_DIR, LOON_DIR):
            if write_if_changed(
                target_dir / f"{name}.list",
                build_header(name, updated) + rules,
                label=name,
            ):
                changed += 1
    return changed


def sync_custom_rules(updated: str) -> int:
    """Normalize the hand-maintained lists and mirror them into Loon/.

    Both directories get the canonical order; Loon additionally drops
    PROCESS-NAME rules, which Loon does not support.
    """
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
        rules = canonical(rules_without_blanks(lines[4:]))
        if write_if_changed(source, build_header(name, updated) + rules, label=name):
            changed += 1
        loon_rules = [rule for rule in rules if not rule.startswith("PROCESS-NAME,")]
        if write_if_changed(
            LOON_DIR / f"{name}.list",
            build_header(name, updated) + loon_rules,
            label=name,
        ):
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
                target_dir / f"{name}.list", header + canonical(loon_rules), label=name
            ):
                changed += 1
    return changed


def main() -> int:
    updated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"run at {updated} (local time)")
    try:
        changed = sync_custom_rules(updated)
        changed += sync_game_rulesets(updated)
        changed += sync_upstream_rulesets(updated)
    except Exception as exc:  # noqa: BLE001 - surface any failure to CI logs
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"done: {changed} file(s) updated")
    return 0


if __name__ == "__main__":
    sys.exit(main())
