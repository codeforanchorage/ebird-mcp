"""The bundled eBird region list, and the search behind ``find_region``.

eBird answers an observation query for a regionCode it does not recognise
with HTTP 200 and an empty list, exactly what a real but quiet region
returns. A guessed code therefore fails silently. This module is how a
caller turns a place name into a real code, or checks a code it already
has, without spending any eBird quota: ``data/regions.json`` holds every
country, subnational1 (state / province) and subnational2 (county) code,
built by ``scripts/refresh_regions.py`` and committed.

Hotspot L-codes are not regions and are not in the list; they come from
``get_hotspots`` / ``get_nearby_hotspots``.
"""

import difflib
import json
import logging
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional

logger = logging.getLogger(__name__)

_REGIONS_PATH = Path(__file__).parent / "data" / "regions.json"

REGION_TYPES = ("country", "subnational1", "subnational2")

_NON_WORD_RE = re.compile(r"[^\w]+", re.UNICODE)

# What people type for regions eBird names differently from everyday
# speech. Keys are normalized queries.
_ALIASES = {
    "usa": "US",
    "united states of america": "US",
    "america": "US",
    "uk": "GB",
    "britain": "GB",
    "great britain": "GB",
    "washington dc": "US-DC",
}


class Region(NamedTuple):
    code: str
    name: str
    type: str
    parent: Optional[str]     # code of the containing region; None for a country
    full_name: str            # "Anchorage Municipality, Alaska, United States"
    # Search keys, precomputed once per container.
    norm_name: str
    name_words: tuple
    context_words: frozenset  # words of the ancestors' names, plus code parts


class RegionIndex(NamedTuple):
    regions: List[Region]            # sorted by code
    by_code: Dict[str, Region]
    children: Dict[str, List[Region]]


_index: Optional[RegionIndex] = None
_load_attempted = False


def normalize(text: Any) -> str:
    """Fold case, accents and punctuation: 'cote d ivoire' finds
    "Côte d'Ivoire" and 'yukon koyukuk' finds 'Yukon-Koyukuk'."""
    if not isinstance(text, str):
        return ""
    if text.isascii():
        # Nothing to decompose and no accents to strip. Most region names
        # are ASCII, and the per-character pass below was most of the
        # index build.
        stripped = text.replace("'", "")
    else:
        decomposed = unicodedata.normalize("NFKD", text)
        stripped = "".join(
            c for c in decomposed if not unicodedata.combining(c)
        )
        stripped = stripped.replace("'", "").replace("’", "")
    return " ".join(_NON_WORD_RE.sub(" ", stripped.casefold()).split())


def build_index(pairs: List[Any]) -> RegionIndex:
    """Index ``[code, name]`` pairs. Type and parent come from the code."""
    names = {
        p[0]: p[1]
        for p in pairs
        if isinstance(p, (list, tuple))
        and len(p) == 2
        and isinstance(p[0], str)
        and isinstance(p[1], str)
    }
    # Each name is normalized once, however many regions sit under it
    # (a country's name is an ancestor of every county in it).
    norm_names: Dict[str, str] = {}
    norm_words: Dict[str, List[str]] = {}

    def norm(code: str) -> str:
        if code not in norm_names:
            norm_names[code] = normalize(names[code])
            norm_words[code] = norm_names[code].split()
        return norm_names[code]

    regions: List[Region] = []
    for code in sorted(names):
        parts = code.split("-")
        level = min(len(parts), 3) - 1
        parent = "-".join(parts[:-1]) if level else None
        ancestors = [
            "-".join(parts[:n]) for n in range(len(parts) - 1, 0, -1)
        ]
        ancestors = [a for a in ancestors if a in names]
        ancestor_names = [names[a] for a in ancestors]
        context = set()
        for ancestor in ancestors:
            norm(ancestor)
            context.update(norm_words[ancestor])
        # 'springfield il' and 'anchorage ak': the code's own parts are
        # how people abbreviate the containing state or country.
        context.update(part.casefold() for part in parts[:-1])
        norm_name = norm(code)
        regions.append(
            Region(
                code=code,
                name=names[code],
                type=REGION_TYPES[level],
                parent=parent,
                full_name=", ".join([names[code], *ancestor_names]),
                norm_name=norm_name,
                name_words=tuple(norm_words[code]),
                context_words=frozenset(context),
            )
        )
    by_code = {r.code: r for r in regions}
    children: Dict[str, List[Region]] = {}
    for region in regions:
        if region.parent:
            children.setdefault(region.parent, []).append(region)
    return RegionIndex(regions, by_code, children)


def load_index() -> Optional[RegionIndex]:
    """Module-level lazy load (~21,000 regions), kept for the life of a
    warm container, so the first ``find_region`` in a container pays for
    the build: about 70 ms on a desktop, but the 512 MB Lambda is roughly
    ten times slower at it (1.3 s was logged in prod before the build
    was trimmed by a third). None if the file is missing or unreadable;
    the tool then says so instead of answering 'no match'."""
    global _index, _load_attempted
    if _index is not None:
        return _index
    if _load_attempted:
        return None
    _load_attempted = True
    try:
        with open(_REGIONS_PATH, encoding="utf-8") as f:
            pairs = json.load(f)
        if not isinstance(pairs, list) or not pairs:
            logger.warning("Bundled region list has unexpected shape")
            return None
        _index = build_index(pairs)
        logger.info("Loaded bundled eBird regions: %d", len(_index.regions))
        return _index
    except Exception as e:
        logger.warning("Failed to load bundled region list: %s", e)
        return None


def _in_scope(
    region: Region, parent: Optional[str], region_type: Optional[str]
) -> bool:
    if region_type and region.type != region_type:
        return False
    if parent and not region.code.startswith(parent + "-"):
        return False
    return True


def _match_rank(
    region: Region, query: str, tokens: List[str], raw: str
) -> Optional[int]:
    """Lower is better; None is no match. Every token must match."""
    if raw == region.code.casefold():
        return 0
    if query == region.norm_name:
        return 1
    if _ALIASES.get(query) == region.code:
        return 1
    # "cote d ivoire" for "Côte d'Ivoire": the apostrophe folds away in
    # the name but a typed space does not, so compare without spaces too.
    if query.replace(" ", "") == region.norm_name.replace(" ", ""):
        return 1
    # 'ak', 'qc', 'eng': the last part of a state or province code is
    # its everyday abbreviation.
    if region.type == "subnational1" and raw == region.code.casefold().split("-")[-1]:
        return 2
    if region.norm_name.startswith(query):
        return 3
    words = region.name_words
    if all(any(w.startswith(t) for w in words) for t in tokens):
        return 4
    # Some words name the region and the rest name where it is:
    # 'anchorage alaska', 'springfield il', 'york england'.
    own = [t for t in tokens if any(w.startswith(t) for w in words)]
    if own and all(
        t in own
        or any(c == t or (len(t) > 2 and c.startswith(t))
               for c in region.context_words)
        for t in tokens
    ):
        # 'york england' is York before it is North Yorkshire.
        return 5 if " ".join(own) == region.norm_name else 6
    # Substrings last, and only for words long enough to mean something:
    # 'usa' should not find Lusaka.
    if all(len(t) >= 4 and t in region.norm_name for t in tokens):
        return 7
    return None


def search_regions(
    index: RegionIndex,
    query: Optional[str],
    parent: Optional[str] = None,
    region_type: Optional[str] = None,
) -> List[Region]:
    """Regions matching ``query``, best first.

    ``query`` matches a region code exactly, or a name by whole name,
    prefix, or words (every word must match the name or, failing that,
    the names and codes of the regions containing it). ``parent`` keeps
    only regions inside that code; ``region_type`` keeps one level.

    With no ``query``, lists what ``parent`` contains: its direct
    children, or every descendant of ``region_type``.
    """
    if not query:
        if not parent:
            if region_type == "country":
                return [r for r in index.regions if r.type == "country"]
            return []
        if region_type:
            found = [
                r for r in index.regions if _in_scope(r, parent, region_type)
            ]
        else:
            found = list(index.children.get(parent, ()))
        return sorted(found, key=lambda r: (normalize(r.name), r.code))

    normalized = normalize(query)
    tokens = normalized.split()
    raw = query.strip().casefold()
    if not tokens:
        return []
    ranked = []
    for region in index.regions:
        if not _in_scope(region, parent, region_type):
            continue
        rank = _match_rank(region, normalized, tokens, raw)
        if rank is None:
            continue
        level = REGION_TYPES.index(region.type)
        ranked.append((rank, level, region.norm_name, region.code, region))
    ranked.sort(key=lambda r: r[:4])
    return [r[4] for r in ranked]


def suggest_region_names(
    index: RegionIndex,
    query: str,
    parent: Optional[str] = None,
    region_type: Optional[str] = None,
    limit: int = 5,
) -> List[Region]:
    """Closest names for a query that matched nothing (typo recovery).
    Only reached on the zero-match path."""
    normalized = normalize(query)
    if not normalized:
        return []
    by_norm: Dict[str, Region] = {}
    for region in index.regions:
        if not _in_scope(region, parent, region_type):
            continue
        by_norm.setdefault(region.norm_name, region)
    candidates: List[Region] = []

    # Region names carry words nobody types ('Anchorage Municipality'), so
    # a misspelled 'anchorge' is close to no whole name. Correct the query
    # word by word and search again; this goes first because it finds the
    # place the caller meant rather than a name that merely looks similar.
    # A misspelled word is matched against several near words, not one:
    # the nearest word to 'alsaka' is 'asaka', and Alaska is the second.
    vocabulary = sorted({w for r in by_norm.values() for w in r.name_words})
    known = set(vocabulary)
    variants: List[List[str]] = [[]]
    for token in normalized.split():
        if token in known:
            options = [token]
        else:
            options = difflib.get_close_matches(
                token, vocabulary, n=3, cutoff=0.75
            )
        variants = [v + [o] for v in variants for o in options][:9]
    for words in variants:
        if words:
            candidates.extend(
                search_regions(index, " ".join(words), parent, region_type)[:limit]
            )

    close = difflib.get_close_matches(
        normalized, list(by_norm), n=limit, cutoff=0.75
    )
    candidates.extend(by_norm[c] for c in close)

    # A country or state is the likelier target of a short misspelling
    # than one of 17,000 counties; the sort is stable within a level.
    candidates.sort(key=lambda r: REGION_TYPES.index(r.type))
    found: List[Region] = []
    seen = set()
    for region in candidates:
        if region.code not in seen:
            seen.add(region.code)
            found.append(region)
    return found[:limit]


def region_row(region: Region) -> Dict[str, Any]:
    """The plain dict the plugin formats and ships."""
    return {
        "code": region.code,
        "name": region.name,
        "fullName": region.full_name,
        "type": region.type,
        "parent": region.parent,
    }
