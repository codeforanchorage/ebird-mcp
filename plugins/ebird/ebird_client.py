"""Async HTTP client for the eBird API.

Wraps the endpoints used by the JS stdio reference server (10 tools).

Each public method returns ``(data, url, params)`` — the data, the fully
qualified URL that was hit, and the params dict that was sent. The plugin
echoes those back in tool responses so the LLM cannot omit attribution
or misreport what was asked.
"""

import csv
import datetime as _dt
import difflib
import json
import logging
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from plugins.ebird import regions

logger = logging.getLogger(__name__)


# Daily soft-gate against the upstream eBird quota (1000 calls/day). Per-warm-
# container counter — multiple Lambda containers each track independently, so
# the *aggregate* allowance is higher than the threshold below. This is
# deliberate: the goal is friendly degradation (clear "try tomorrow" error
# before eBird itself 429s mid-response), not exact quota accounting. WAF and
# the bundled taxonomy do the heavy lifting; this is the last line of defense.
DAILY_QUOTA_SOFT_LIMIT = 900
_quota_state: Dict[str, Any] = {"date": None, "count": 0}


class QuotaExhausted(Exception):
    """Raised before an HTTP call when this container's daily counter has
    hit DAILY_QUOTA_SOFT_LIMIT. The plugin catches this explicitly so the
    user gets a clean 'try tomorrow' message instead of an upstream 429."""


def _quota_check_and_bump() -> None:
    today = _dt.datetime.now(_dt.timezone.utc).date()
    if _quota_state["date"] != today:
        _quota_state["date"] = today
        _quota_state["count"] = 0
    if _quota_state["count"] >= DAILY_QUOTA_SOFT_LIMIT:
        raise QuotaExhausted(
            "This eBird MCP server's daily upstream quota is nearly exhausted "
            "(shared free instance, ~1000 eBird calls/day total). Please try "
            "again after UTC midnight, or self-host your own instance for "
            "uninterrupted access — see "
            "https://github.com/codeforanchorage/ebird-mcp."
        )
    _quota_state["count"] += 1
    # Periodic visibility in CloudWatch without log-spam on every call.
    if _quota_state["count"] % 100 == 0:
        logger.info(
            "eBird upstream call count for this container today: %d / %d",
            _quota_state["count"],
            DAILY_QUOTA_SOFT_LIMIT,
        )

# Bundled taxonomy snapshot, refreshed at deploy time by
# scripts/refresh_taxonomy.py. Serving get_taxonomy from this file saves the
# eBird daily-quota call. eBird publishes new taxonomy ~annually, so a deploy
# cadence is more than fresh enough.
_BUNDLE_PATH = Path(__file__).parent / "data" / "taxonomy.json"
_bundle_cache: Optional[List[Dict[str, Any]]] = None
_bundle_load_attempted = False


def _load_bundled_taxonomy() -> Optional[List[Dict[str, Any]]]:
    """Module-level lazy load. Survives warm invocations within one Lambda
    container; cold starts pay a one-time ~50–200 ms read+parse. Returns None
    if the bundle is missing or unreadable, so callers can fall through to the
    live API without a hard failure."""
    global _bundle_cache, _bundle_load_attempted
    if _bundle_cache is not None:
        return _bundle_cache
    if _bundle_load_attempted:
        return None
    _bundle_load_attempted = True

    if not _BUNDLE_PATH.exists():
        logger.info("Bundled taxonomy not present at %s; will use live API", _BUNDLE_PATH)
        return None
    try:
        with open(_BUNDLE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list) or not data:
            logger.warning("Bundled taxonomy has unexpected shape; ignoring")
            return None
        _bundle_cache = data
        logger.info("Loaded bundled eBird taxonomy: %d entries", len(data))
        return _bundle_cache
    except Exception as e:
        logger.warning("Failed to load bundled taxonomy: %s", e)
        return None


# ---- Taxonomy search --------------------------------------------------------
#
# get_taxonomy returns the taxonomy in taxonomic order, and no client reads
# 11,000 rows to find one bird: American Robin is species row ~9,000, far
# past both the 20 entries the text shows and the 5,000 structuredContent
# keeps. `query` is how a caller actually resolves a name to a speciesCode.
# It runs in-process over the entries (the bundle, or a live response for a
# non-English locale), so it costs no eBird quota beyond the fetch itself.

_NON_WORD_RE = re.compile(r"[^\w]+", re.UNICODE)

# One normalized record per entry:
# (name, sci, banding codes, other name codes, speciesCode).
_SearchKey = Tuple[str, str, frozenset, frozenset, str]

_bundle_index: Optional[List[_SearchKey]] = None


def _normalize(text: Any) -> str:
    """Fold case, accents and punctuation so 'ruppells vulture' finds
    "Rüppell's Vulture" and 'black capped' finds 'Black-capped'."""
    if not isinstance(text, str):
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    stripped = stripped.replace("'", "").replace("\u2019", "")
    return " ".join(_NON_WORD_RE.sub(" ", stripped.casefold()).split())


def _search_key(entry: Dict[str, Any]) -> _SearchKey:
    def codes(*fields: str) -> frozenset:
        return frozenset(
            code.casefold()
            for field in fields
            for code in entry.get(field) or ()
            if isinstance(code, str)
        )

    species_code = entry.get("speciesCode")
    return (
        _normalize(entry.get("comName")),
        _normalize(entry.get("sciName")),
        codes("bandingCodes"),
        codes("comNameCodes", "sciNameCodes"),
        species_code.casefold() if isinstance(species_code, str) else "",
    )


def _match_rank(
    key: _SearchKey, query: str, tokens: List[str], raw: str
) -> Optional[int]:
    """Lower is better; None is no match. Every token must match."""
    name, sci, banding, other_codes, species_code = key
    if raw == species_code:
        return 0
    if query == name:
        return 1
    if query == sci or raw in banding:
        return 2
    # eBird's comNameCodes / sciNameCodes are looser search aliases: AMRO
    # is the banding code for American Robin but also an alias elsewhere.
    if raw in other_codes:
        return 3
    if name.startswith(query):
        return 4
    words = name.split()
    if all(any(w.startswith(t) for w in words) for t in tokens):
        return 5
    if all(t in name for t in tokens):
        return 6
    haystack = f"{name} {sci}"
    if all(t in haystack for t in tokens):
        return 7
    return None


def search_taxonomy(
    entries: List[Dict[str, Any]],
    query: str,
    index: Optional[List[_SearchKey]] = None,
) -> List[Dict[str, Any]]:
    """Entries matching `query`, best match first.

    Matches the common name, scientific name, speciesCode and the 4-letter
    banding / name codes. Ties keep full species ahead of subspecies,
    hybrids and the like, then taxonomic order.
    """
    normalized = _normalize(query)
    tokens = normalized.split()
    if not tokens:
        return []
    raw = query.strip().casefold()
    if index is None:
        index = [_search_key(e) for e in entries]

    ranked = []
    for position, (entry, key) in enumerate(zip(entries, index)):
        rank = _match_rank(key, normalized, tokens, raw)
        if rank is None:
            continue
        not_species = 0 if entry.get("category") == "species" else 1
        ranked.append((rank, not_species, position, entry))
    ranked.sort(key=lambda r: r[:3])
    return [r[3] for r in ranked]


def suggest_taxon_names(query: str, limit: int = 5) -> List[str]:
    """Closest English common names for a query that matched nothing —
    typo recovery ('cardnial', 'amercan robin'). Bundle only; an empty list
    if it is absent. Only reached on the zero-match path, so the ~40 ms it
    costs is never paid by a query that worked."""
    bundle = _load_bundled_taxonomy()
    normalized = _normalize(query)
    if bundle is None or not normalized:
        return []
    species = [e for e in bundle if e.get("category") == "species"]
    by_norm: Dict[str, str] = {}
    vocabulary = set()
    for entry in species:
        name = entry.get("comName")
        if isinstance(name, str):
            norm = _normalize(name)
            by_norm.setdefault(norm, name)
            vocabulary.update(norm.split())

    close = difflib.get_close_matches(
        normalized, list(by_norm), n=limit, cutoff=0.75
    )
    if close:
        return [by_norm[c] for c in close]

    # No whole name is close: correct the query word by word and search
    # again, so one misspelled word in a short query still gets somewhere.
    words = sorted(vocabulary)
    corrected = []
    for token in normalized.split():
        if token in vocabulary:
            corrected.append(token)
            continue
        nearest = difflib.get_close_matches(token, words, n=1, cutoff=0.75)
        if not nearest:
            return []
        corrected.append(nearest[0])
    found = search_taxonomy(species, " ".join(corrected))
    return [e["comName"] for e in found[:limit] if e.get("comName")]


# speciesCode -> taxonomy entry, for the bundle it was built from. Keyed on
# the bundle object itself so a replaced bundle is never served stale.
_by_code_cache: Optional[Tuple[Any, Dict[str, Dict[str, Any]]]] = None


def _bundled_taxa_by_code() -> Optional[Dict[str, Dict[str, Any]]]:
    """The bundled taxonomy keyed by speciesCode; None without a bundle."""
    global _by_code_cache
    bundle = _load_bundled_taxonomy()
    if bundle is None:
        return None
    if _by_code_cache is None or _by_code_cache[0] is not bundle:
        by_code = {
            e["speciesCode"]: e
            for e in bundle
            if isinstance(e, dict) and isinstance(e.get("speciesCode"), str)
        }
        _by_code_cache = (bundle, by_code)
    return _by_code_cache[1]


def taxonomy_matches(query: str, limit: int = 3) -> Optional[List[str]]:
    """Common names of the best taxonomy matches for `query`, anywhere in
    the world; None without a bundle. Lets a species-list miss say whether
    eBird knows the bird at all."""
    global _bundle_index
    bundle = _load_bundled_taxonomy()
    if bundle is None:
        return None
    if _bundle_index is None or len(_bundle_index) != len(bundle):
        _bundle_index = [_search_key(e) for e in bundle]
    found = search_taxonomy(bundle, query, _bundle_index)
    return [e["comName"] for e in found[:limit] if e.get("comName")]


class SpeciesList(list):
    """The taxa of a region's species list (after any `query` filter).

    ``region_total`` is the size of the region's whole list, which a
    filtered result would otherwise lose: zero matches out of 310 and zero
    out of zero are different answers. ``named`` is False when no bundled
    taxonomy was available to turn codes into names.
    """

    region_total: int = 0
    named: bool = True


def _detail_param(detail: str) -> Optional[str]:
    """`detail` as sent upstream: 'full', or nothing — simple is eBird's
    default, and leaving it out keeps the echoed query minimal."""
    return "full" if detail == "full" else None


CHECKLIST_STATS_FIELDS = ("numChecklists", "numContributors", "numSpecies")


class RegionListUnavailable(Exception):
    """The bundled region list is missing or unreadable."""


class UnknownParentRegion(Exception):
    """find_regions was given a `parent` that is not a region code."""


# A response envelope from the eBird API. Carrying the URL and params alongside
# the data lets the plugin attach provenance without reconstructing the request.
ApiResponse = Tuple[Any, str, Dict[str, Any]]


class EBirdClient:
    """Thin async client over the eBird v2 REST API."""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.ebird.org/v2",
        timeout: int = 30,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._http: Optional[httpx.AsyncClient] = None

    @property
    def _client(self) -> httpx.AsyncClient:
        """The HTTP client, built on first use. On Lambda the plugin is
        re-initialized for every request, and building a client loads the
        TLS trust store: a call served from the taxonomy bundle should
        not pay for a connection it never opens."""
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self.base_url,
                headers={"X-eBirdApiToken": self.api_key},
                timeout=self.timeout,
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def _get(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        accept_json: bool = True,
    ) -> ApiResponse:
        """Run a GET against the eBird API.

        Returns ``(body, full_url, clean_params)``. ``body`` is parsed JSON
        when ``accept_json`` is True, otherwise the raw response text.
        """
        # Counted here so bundle-served paths (which never reach _get) don't
        # consume the budget. Raises QuotaExhausted before any network I/O.
        _quota_check_and_bump()

        clean_params: Dict[str, Any] = {}
        if params:
            for key, value in params.items():
                if value is None:
                    continue
                if isinstance(value, bool):
                    clean_params[key] = "true" if value else "false"
                else:
                    clean_params[key] = value

        accept = "application/json" if accept_json else "text/plain"
        response = await self._client.get(
            endpoint, params=clean_params, headers={"Accept": accept}
        )
        response.raise_for_status()
        body = response.json() if accept_json else response.text
        return body, f"{self.base_url}{endpoint}", clean_params

    # ---- Observations -----------------------------------------------------

    async def get_recent_observations(
        self,
        region_code: str,
        back: Optional[int] = None,
        max_results: Optional[int] = None,
        include_provisional: Optional[bool] = None,
        hotspot: Optional[bool] = None,
    ) -> ApiResponse:
        # No `detail` here: eBird offers it on the two notable endpoints
        # only. (A "/recent/detailed" path is read as speciesCode
        # "detailed" and answers 400.)
        return await self._get(
            f"/data/obs/{region_code}/recent",
            params={
                "back": back,
                "maxResults": max_results,
                "includeProvisional": include_provisional,
                "hotspot": hotspot,
            },
        )

    async def get_recent_observations_for_species(
        self,
        region_code: str,
        species_code: str,
        back: Optional[int] = None,
        max_results: Optional[int] = None,
        include_provisional: Optional[bool] = None,
        hotspot: Optional[bool] = None,
    ) -> ApiResponse:
        endpoint = f"/data/obs/{region_code}/recent/{species_code}"
        return await self._get(
            endpoint,
            params={
                "back": back,
                "maxResults": max_results,
                "includeProvisional": include_provisional,
                "hotspot": hotspot,
            },
        )

    async def get_historic_observations(
        self,
        region_code: str,
        year: int,
        month: int,
        day: int,
        max_results: Optional[int] = None,
        include_provisional: Optional[bool] = None,
        hotspot: Optional[bool] = None,
    ) -> ApiResponse:
        """Observations on one calendar day: one row per species, the
        latest of that day (eBird's default rank). eBird answers a date
        that does not exist with HTTP 500, so the caller validates it."""
        return await self._get(
            f"/data/obs/{region_code}/historic/{year}/{month}/{day}",
            params={
                "maxResults": max_results,
                "includeProvisional": include_provisional,
                "hotspot": hotspot,
            },
        )

    async def get_checklist_stats(
        self, region_code: str, year: int, month: int, day: int
    ) -> ApiResponse:
        """Checklists, contributors and species for a region on one day.

        eBird returns one object; it comes back here as a one-row list so
        it travels the same envelope as every other tool. A count eBird
        did not send as an integer is None, never 0.
        """
        data, url, sent = await self._get(
            f"/product/stats/{region_code}/{year}/{month}/{day}"
        )
        row: Dict[str, Any] = {
            "regionCode": region_code,
            "date": f"{year:04d}-{month:02d}-{day:02d}",
        }
        for field in CHECKLIST_STATS_FIELDS:
            value = data.get(field) if isinstance(data, dict) else None
            is_count = isinstance(value, int) and not isinstance(value, bool)
            row[field] = value if is_count else None
        return [row], url, sent

    async def get_notable_observations(
        self,
        region_code: str,
        back: Optional[int] = None,
        max_results: Optional[int] = None,
        detail: str = "simple",
    ) -> ApiResponse:
        # `detail` is a QUERY parameter (?detail=full), not a path segment.
        return await self._get(
            f"/data/obs/{region_code}/recent/notable",
            params={
                "back": back,
                "maxResults": max_results,
                "detail": _detail_param(detail),
            },
        )

    async def get_nearby_observations(
        self,
        lat: float,
        lng: float,
        dist: Optional[int] = None,
        back: Optional[int] = None,
        max_results: Optional[int] = None,
        include_provisional: Optional[bool] = None,
        hotspot: Optional[bool] = None,
    ) -> ApiResponse:
        return await self._get(
            "/data/obs/geo/recent",
            params={
                "lat": lat,
                "lng": lng,
                "dist": dist,
                "back": back,
                "maxResults": max_results,
                "includeProvisional": include_provisional,
                "hotspot": hotspot,
            },
        )

    async def get_nearby_notable_observations(
        self,
        lat: float,
        lng: float,
        dist: Optional[int] = None,
        back: Optional[int] = None,
        max_results: Optional[int] = None,
        detail: str = "simple",
    ) -> ApiResponse:
        return await self._get(
            "/data/obs/geo/recent/notable",
            params={
                "lat": lat,
                "lng": lng,
                "dist": dist,
                "back": back,
                "maxResults": max_results,
                "detail": _detail_param(detail),
            },
        )

    async def get_nearby_observations_for_species(
        self,
        lat: float,
        lng: float,
        species_code: str,
        dist: Optional[int] = None,
        back: Optional[int] = None,
        max_results: Optional[int] = None,
        include_provisional: Optional[bool] = None,
    ) -> ApiResponse:
        return await self._get(
            f"/data/obs/geo/recent/{species_code}",
            params={
                "lat": lat,
                "lng": lng,
                "dist": dist,
                "back": back,
                "maxResults": max_results,
                "includeProvisional": include_provisional,
            },
        )

    # ---- Hotspots ---------------------------------------------------------

    async def get_hotspots(
        self,
        region_code: str,
        back: Optional[int] = None,
    ) -> ApiResponse:
        # The /ref/hotspot/{region} endpoint returns CSV by default; force JSON.
        return await self._get(
            f"/ref/hotspot/{region_code}",
            params={"back": back, "fmt": "json"},
        )

    async def get_nearby_hotspots(
        self,
        lat: float,
        lng: float,
        dist: Optional[int] = None,
        back: Optional[int] = None,
    ) -> ApiResponse:
        params = {
            "lat": lat,
            "lng": lng,
            "dist": dist,
            "back": back,
            "fmt": "json",
        }
        try:
            return await self._get("/ref/hotspot/geo", params=params)
        except ValueError as e:
            # The endpoint occasionally returns CSV even with fmt=json, which
            # surfaces as a JSON decode error (a ValueError). Fall back to
            # parsing the text response into a minimal hotspot shape.
            #
            # Deliberately NOT `except Exception`: a timeout, a 4xx/5xx or
            # QuotaExhausted is not a format problem, and re-requesting on
            # one doubles the upstream calls (and the quota spent) for a
            # request that fails the same way again.
            logger.warning(
                f"Falling back to text response for nearby hotspots: {e}"
            )
            params_text = {k: v for k, v in params.items() if k != "fmt"}
            text, url, sent = await self._get(
                "/ref/hotspot/geo", params=params_text, accept_json=False
            )
            return _parse_hotspot_text(text, lat, lng), url, sent

    # ---- Taxonomy ---------------------------------------------------------

    async def get_taxonomy(
        self,
        locale: str = "en",
        cat: Optional[str] = "species",
        query: Optional[str] = None,
    ) -> ApiResponse:
        """Taxonomy entries, optionally searched by name or code.

        ``cat`` None means every category. ``query`` is applied in-process
        (see search_taxonomy) and is never sent upstream; it is echoed in
        the returned params because it shaped the result.
        """
        global _bundle_index
        wanted = (
            {c.strip() for c in cat.split(",") if c.strip()} if cat else set()
        )
        sent: Dict[str, Any] = {"locale": locale, "fmt": "json"}
        if cat:
            sent["cat"] = cat
        url = f"{self.base_url}/ref/taxonomy/ebird"

        # Serve the common case (English) from the bundled snapshot to save
        # daily eBird quota. The bundle holds every category, so we filter
        # in-process by `cat`. Non-English locales fall through to the live
        # API since the bundle is locale=en only.
        bundle = _load_bundled_taxonomy() if locale == "en" else None
        if bundle is not None:
            if query:
                if _bundle_index is None or len(_bundle_index) != len(bundle):
                    _bundle_index = [_search_key(e) for e in bundle]
                found = search_taxonomy(bundle, query, _bundle_index)
                if wanted:
                    found = [e for e in found if e.get("category") in wanted]
                return found, url, {**sent, "query": query}
            filtered = (
                [e for e in bundle if e.get("category") in wanted]
                if wanted
                else list(bundle)
            )
            return filtered, url, sent

        data, url, sent = await self._get("/ref/taxonomy/ebird", params=sent)
        if query and isinstance(data, list):
            data = search_taxonomy(data, query)
            sent = {**sent, "query": query}
        return data, url, sent

    # ---- Regions ----------------------------------------------------------

    async def find_regions(
        self,
        query: Optional[str] = None,
        parent: Optional[str] = None,
        region_type: Optional[str] = None,
    ) -> ApiResponse:
        """Region codes by name, from the bundled region list.

        Never calls eBird: the list is a committed file (see regions.py),
        so the URL returned is where the data came from, not a request
        made now. Raises RegionListUnavailable if the file cannot be read.
        """
        index = regions.load_index()
        if index is None:
            raise RegionListUnavailable(
                "The eBird region list is not available in this "
                "deployment, so region codes cannot be looked up here. "
                "eBird region codes are ISO country codes (US), then "
                "state or province (US-AK), then county (US-AK-020)."
            )
        if parent and parent not in index.by_code:
            raise UnknownParentRegion(parent)
        found = regions.search_regions(index, query, parent, region_type)
        sent: Dict[str, Any] = {"source": "bundled region list"}
        if query:
            sent["query"] = query
        if parent:
            sent["parent"] = parent
        if region_type:
            sent["type"] = region_type
        url = f"{self.base_url}/ref/region/list"
        return [regions.region_row(r) for r in found], url, sent

    async def get_species_list(
        self, region_code: str, query: Optional[str] = None
    ) -> ApiResponse:
        """Every taxon eBird lists for a region, all time, with names.

        eBird returns bare speciesCodes in taxonomic order; the names come
        from the bundled taxonomy, so this is one eBird call whatever the
        size of the list. ``query`` filters in-process (see
        search_taxonomy) and is echoed in the params, never sent upstream.
        A code the bundle does not know keeps its row, without names.
        """
        endpoint = f"/product/spplist/{region_code}"
        codes, url, sent = await self._get(endpoint)
        by_code = _bundled_taxa_by_code()
        entries: List[Dict[str, Any]] = []
        for code in codes if isinstance(codes, list) else []:
            if not isinstance(code, str):
                continue
            known = by_code.get(code) if by_code is not None else None
            entries.append(known if known is not None else {"speciesCode": code})
        total = len(entries)
        if query:
            entries = search_taxonomy(entries, query)
            sent = {**sent, "query": query}
        result = SpeciesList(entries)
        result.region_total = total
        result.named = by_code is not None
        return result, url, sent

    async def get_taxonomy_forms(self, species_code: str) -> ApiResponse:
        # eBird's endpoint is /ref/taxon/forms — NOT /ref/taxonomy/forms
        # (the latter 404s for every species code).
        return await self._get(f"/ref/taxon/forms/{species_code}")


def _parse_hotspot_text(text: str, lat: float, lng: float) -> List[Dict[str, Any]]:
    """Best-effort parser for the eBird hotspot CSV/text fallback.

    Each line of the CSV is:
        locId,countryCode,subnational1Code,subnational2Code,lat,lng,locName,latestObsDt,numSpeciesAllTime
    Older variants only return locId. We accept either. Parsed with the
    csv module because hotspot names contain commas and are then quoted
    ("Kincaid Park, Anchorage"); a plain split shifts every later column.
    """
    out: List[Dict[str, Any]] = []
    for row in csv.reader(text.splitlines()):
        fields = [f.strip() for f in row]
        if not fields or not fields[0]:
            continue
        loc_id = fields[0]
        record: Dict[str, Any] = {
            "locId": loc_id,
            "locName": fields[6] if len(fields) > 6 else f"Hotspot {loc_id}",
            "lat": float(fields[4]) if len(fields) > 4 and fields[4] else lat,
            "lng": float(fields[5]) if len(fields) > 5 and fields[5] else lng,
        }
        for key, index in (
            ("countryCode", 1),
            ("subnational1Code", 2),
            ("subnational2Code", 3),
            ("latestObsDt", 7),
        ):
            if len(fields) > index and fields[index]:
                record[key] = fields[index]
        if len(fields) > 8 and fields[8]:
            try:
                record["numSpeciesAllTime"] = int(fields[8])
            except ValueError:
                pass
        out.append(record)
    return out
