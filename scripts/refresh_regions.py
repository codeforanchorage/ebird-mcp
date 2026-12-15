#!/usr/bin/env python3
"""Rebuild the bundled eBird region list.

Writes ``plugins/ebird/data/regions.json``: every eBird country,
subnational1 (state / province) and subnational2 (county) code with its
name, which is what ``find_region`` searches. Unlike the taxonomy bundle
this file IS committed, and this script is NOT part of a deploy:

- eBird has no "whole world" form of the subnational lists
  (``/ref/region/list/subnational1/world`` answers 200 with ``[]``), so a
  full build is one call for the countries and then two per country —
  about 500 calls, half of the key's daily eBird allowance. They are
  made one at a time: eBird answers a parallel burst with HTTP 429.
- Region codes change rarely (they are ISO 3166 plus county codes).

Run it by hand when eBird adds or renames regions, then commit the file:

    python scripts/refresh_regions.py

Reads the API key from ``config.yaml``. The output is a JSON list of
``[code, name]`` pairs sorted by code; a region's type and parent are
derivable from the code (US / US-AK / US-AK-020), so they are not stored.
"""

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.yaml"
OUTPUT_PATH = PROJECT_ROOT / "plugins" / "ebird" / "data" / "regions.json"
BASE = "https://api.ebird.org/v2/ref/region/list"
PAUSE_SECONDS = 0.25      # between calls
RETRY_WAITS = (5, 15, 45)  # after a 429


def _fetch(api_key: str, region_type: str, parent: str) -> list:
    req = urllib.request.Request(
        f"{BASE}/{region_type}/{parent}",
        headers={"X-eBirdApiToken": api_key},
    )
    for wait in (*RETRY_WAITS, None):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 or wait is None:
                raise
            time.sleep(wait)
    time.sleep(PAUSE_SECONDS)
    if not isinstance(data, list):
        raise ValueError(f"{region_type}/{parent}: response is not a list")
    return data


def main() -> int:
    if not CONFIG_PATH.exists():
        print(f"config.yaml not found at {CONFIG_PATH}", file=sys.stderr)
        return 1
    with open(CONFIG_PATH, encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}
    api_key = config.get("plugins", {}).get("ebird", {}).get("api_key", "")
    if not api_key or api_key == "REPLACE_ME":
        print(
            "plugins.ebird.api_key is missing or still REPLACE_ME in config.yaml",
            file=sys.stderr,
        )
        return 1

    try:
        countries = _fetch(api_key, "country", "world")
        jobs = [
            (level, c["code"])
            for c in countries
            for level in ("subnational1", "subnational2")
        ]
        results = [_fetch(api_key, *job) for job in jobs]
    except (urllib.error.URLError, ValueError, KeyError) as e:
        # All or nothing: a partial list would silently drop whole
        # countries, and the previous file is better than that.
        print(f"Region refresh failed, file left unchanged: {e}", file=sys.stderr)
        return 1

    regions = {}
    for batch in [countries, *results]:
        for entry in batch:
            code, name = entry.get("code"), entry.get("name")
            if isinstance(code, str) and isinstance(name, str):
                regions[code] = name
    if len(regions) < len(countries):
        print("Unexpected region response; file left unchanged", file=sys.stderr)
        return 1

    pairs = sorted(regions.items())
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8", newline="\n") as f:
        # One region per line: a refresh then diffs as the regions that
        # changed, not as one rewritten line.
        f.write("[\n")
        f.write(
            ",\n".join(
                json.dumps(pair, ensure_ascii=False, separators=(",", ":"))
                for pair in pairs
            )
        )
        f.write("\n]\n")

    levels = [0, 0, 0]
    for code, _ in pairs:
        levels[min(code.count("-"), 2)] += 1
    print(
        f"Wrote {len(pairs):,} regions ({levels[0]} countries, "
        f"{levels[1]:,} subnational1, {levels[2]:,} subnational2) to "
        f"{OUTPUT_PATH.relative_to(PROJECT_ROOT)} "
        f"({OUTPUT_PATH.stat().st_size // 1024:,} KB) "
        f"in {1 + len(jobs)} eBird calls"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
