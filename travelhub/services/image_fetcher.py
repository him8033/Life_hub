"""Reusable service to discover, filter, and download TravelSpot images."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from io import BytesIO
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageOps, UnidentifiedImageError

USER_AGENT = "LifeHubTravelMediaFetcher/1.0 (https://github.com/life-hub; local-seeder)"

WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"

BAD_WIKI_TITLE_WORDS = {
    "blast",
    "attack",
    "riot",
    "protest",
    "murder",
    "accident",
    "case",
    "election",
    "constituency",
    "list of",
    "history of",
    "siege of",
    "metro station",
    "power station",
}

BAD_IMAGE_KEYWORDS = {
    "map",
    "locator",
    "location",
    "diagram",
    "plan",
    "blueprint",
    "floorplan",
    "coat of arms",
    "coat_of_arms",
    "emblem",
    "logo",
    "flag",
    "signature",
    "stamp",
    "coin",
    "inscription",
    "plaque",
    "signboard",
    "notice",
    "ticket",
    "brochure",
    "screenshot",
    "chart",
    "graph",
    "route",
    "icon",
    "symbol",
    "svg",
    "wikimapia",
    "osm",
    "satellite",
    "topographic",
    "relief",
    "commons-logo",
    "ambox",
    "edit-clear",
    "question_book",
    "portal",
    "folder",
    "padlock",
    "crystal_clear",
    "nuvola",
    "stub",
    "disambig",
    "ins ",
    "commissioning",
    "information centre",
    "puppies",
    "puppy",
    "pigeon",
    "selfie",
    "token",
    "medal",
    "souvenir",
    "collage",
    "montage",
    "voter",
    "voters",
    "polling",
    "election",
    "hptdc",
    "ac rooms",
    "deluxe",
    "provisions shop",
}

# Used to avoid cross-city collisions for shared landmark names (e.g. Jantar Mantar).
CONFLICTING_CITIES = {
    "delhi",
    "new delhi",
    "jaipur",
    "varanasi",
    "ujjain",
    "mathura",
    "agra",
    "mumbai",
    "kolkata",
    "chennai",
    "hyderabad",
    "bengaluru",
    "bangalore",
    "pune",
    "ahmedabad",
    "lucknow",
    "amritsar",
    "udaipur",
    "jodhpur",
    "bhopal",
    "patna",
    "kochi",
    "lahore",
    "srinagar",
    "kashmir",
    "jammu",
    "dublin",
    "shimla",
    "manali",
    "himachal",
    "dharamshala",
    "ladakh",
    "leh",
    "goa",
    "kerala",
    "rajasthan",
    "uttarakhand",
    "rishikesh",
    "haridwar",
    "nainital",
    "sikkim",
    "gangtok",
    "darjeeling",
    "ooty",
    "mysore",
    "mysuru",
    "maharashtra",
    "gujarat",
    "odisha",
    "puri",
    "assam",
    "guwahati",
    "shillong",
    "pondicherry",
    "puducherry",
    "andaman",
    "lakshadweep",
    "telangana",
}

STOP_TOKENS = {
    "the",
    "of",
    "and",
    "in",
    "at",
    "on",
    "ki",
    "ka",
    "ke",
    "fort",
    "temple",
    "garden",
    "gardens",
    "beach",
    "falls",
    "museum",
    "ruins",
    "city",
    "island",
    "shrine",
    "cave",
    "spring",
    "waterfall",
    "peak",
    "valley",
    "lake",
    "gondola",
}

OLD_YEAR_RE = re.compile(r"\b(17\d\d|18\d\d|19[0-8]\d|199\d)s?\b")
CAMERA_PREFIX_RE = re.compile(r"^\d{6,8}[_\-\s]+")
CAMERA_SUFFIX_RE = re.compile(r"(?:\bDxO\b|\bIMG[_\-\s]*\d+\b|\bDSC[_\-\s]*\d+\b)", re.IGNORECASE)


@dataclass
class ImageCandidate:
    file_title: str
    url: str
    width: int
    height: int
    license: str
    caption: str
    source: str
    score: float


def strip_html(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"<[^>]+>", "", text).strip()


def strip_accents(text: str | None) -> str:
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_text(text: str | None) -> str:
    cleaned = strip_accents((text or "").replace("’", "'").replace("‘", "'"))
    return re.sub(r"[^a-z0-9\s]", " ", cleaned.lower()).strip()


def core_tokens(text: str) -> list[str]:
    tokens = [tok for tok in normalize_text(text).split() if len(tok) > 2]
    filtered = [tok for tok in tokens if tok not in STOP_TOKENS]
    return filtered or tokens


def clean_caption(raw_caption: str, fallback_name: str, max_length: int = 160) -> str:
    text = strip_html(raw_caption).replace("_", " ")
    text = CAMERA_PREFIX_RE.sub("", text)
    text = CAMERA_SUFFIX_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip(" -_,.")
    if not text:
        text = fallback_name
    if len(text) > max_length:
        text = text[: max_length - 3].rsplit(" ", 1)[0].rstrip(" ,.-") + "..."
    return text


STATE_SEARCH_ALIASES: dict[str, list[str]] = {
    "Jammu And Kashmir": ["Kashmir", "Jammu", "Jammu Kashmir"],
    "Himachal Pradesh": ["Himachal Pradesh", "Himachal"],
    "Uttarakhand": ["Uttarakhand", "Garhwal", "Kumaon"],
    "Andaman And Nicobar Islands": ["Andaman", "Nicobar", "Port Blair"],
    "The Dadra And Nagar Haveli And Daman And Diu": ["Daman", "Diu", "Silvassa", "Dadra"],
    "Puducherry": ["Puducherry", "Pondicherry"],
}

ALLOWED_REGION_TOKENS: dict[str, set[str]] = {
    "Jammu And Kashmir": {"jammu", "kashmir", "srinagar", "gulmarg", "pahalgam", "sonamarg"},
    "Himachal Pradesh": {
        "himachal",
        "shimla",
        "manali",
        "dharamshala",
        "kullu",
        "spiti",
        "kinnaur",
        "chamba",
        "dalhousie",
        "kasauli",
        "kangra",
    },
    "Uttarakhand": {"uttarakhand", "rishikesh", "haridwar", "nainital", "dehradun", "mussoorie"},
    "Rajasthan": {"rajasthan", "jaipur", "udaipur", "jodhpur", "jaisalmer", "bikaner"},
    "Uttar Pradesh": {"varanasi", "agra", "lucknow", "mathura", "ayodhya", "prayagraj"},
    "Madhya Pradesh": {"bhopal", "ujjain", "indore", "khajuraho", "gwalior"},
    "Tamil Nadu": {"chennai", "ooty", "madurai", "kanyakumari", "mahabalipuram"},
    "Karnataka": {"bengaluru", "bangalore", "mysore", "mysuru", "hampi", "coorg"},
    "Maharashtra": {"mumbai", "pune", "aurangabad", "nashik", "mahabaleshwar"},
    "West Bengal": {"kolkata", "darjeeling", "kalimpong", "sundarbans"},
    "Odisha": {"odisha", "puri", "konark", "bhubaneswar"},
    "Assam": {"assam", "guwahati", "kaziranga", "majuli"},
    "Meghalaya": {"meghalaya", "shillong", "cherrapunji"},
    "Sikkim": {"sikkim", "gangtok", "pelling"},
    "Punjab": {"punjab", "amritsar", "patiala", "chandigarh"},
    "Bihar": {"bihar", "patna", "bodh gaya", "nalanda", "rajgir"},
    "Gujarat": {"gujarat", "ahmedabad", "kutch", "somnath", "dwarka"},
    "Kerala": {"kerala", "kochi", "munnar", "alleppey", "wayanad"},
    "Telangana": {"telangana", "hyderabad", "warangal"},
    "Ladakh": {"ladakh", "leh", "nubra", "pangong"},
    "Puducherry": {"puducherry", "pondicherry", "auroville"},
    "Andaman And Nicobar Islands": {"andaman", "nicobar", "havelock", "port blair"},
}


# Shared rate-limit coordinator so concurrent workers pause politely on HTTP 429.
_RATE_LIMIT_LOCK = threading.Lock()
_COOLDOWN_UNTIL = 0.0


def _wait_for_cooldown() -> None:
    remaining = _COOLDOWN_UNTIL - time.monotonic()
    if remaining > 0:
        time.sleep(remaining)


def _trigger_cooldown(seconds: float) -> None:
    global _COOLDOWN_UNTIL
    with _RATE_LIMIT_LOCK:
        _COOLDOWN_UNTIL = max(_COOLDOWN_UNTIL, time.monotonic() + min(seconds, 20.0))


def _short_state_query(state_name: str) -> str:
    if state_name in STATE_SEARCH_ALIASES:
        return STATE_SEARCH_ALIASES[state_name][0]
    if "Daman" in state_name:
        return "Daman"
    if "Andaman" in state_name:
        return "Andaman"
    return state_name


def _state_queries(state_name: str) -> list[str]:
    if not state_name:
        return []
    aliases = STATE_SEARCH_ALIASES.get(state_name, [_short_state_query(state_name)])
    queries = []
    for item in [*aliases, state_name]:
        if item and item not in queries:
            queries.append(item)
    return queries


def _canonical_file_key(file_title: str) -> str:
    stem = file_title.lower().replace("file:", "").rsplit(".", 1)[0]
    stem = re.sub(r"\s*\([^)]*\)", "", stem)
    return re.sub(r"[\s_\-]+", " ", stem).strip()


def _stripped_spot_name(name: str) -> str:
    stripped = re.sub(
        r"\s+(?:Archaeological Site|Buddhist Stupa|Tourist Lodge and Hills|Wildlife Sanctuary|Bird Sanctuary|Tuna Fishing Village|Fishing Village|Cave Temple|Waterfalls|Waterfall|Sandbar|Gardens|Garden|Temple|Palace|Shrine|Village|Island|Valley|Spring|Beach|Peak|Lake|Fort|City)$",
        "",
        strip_accents(name),
        flags=re.IGNORECASE,
    ).strip()
    ascii_name = strip_accents(name).strip()
    if len(stripped) >= 4 and stripped.lower() != ascii_name.lower():
        return stripped
    return ascii_name if ascii_name != name else ""


class SpotImageFinder:
    """Finds and ranks Wikimedia/Wikipedia image candidates for a TravelSpot."""

    def __init__(self, delay_seconds: float = 0.25, timeout: int = 15) -> None:
        self.delay_seconds = delay_seconds
        self.timeout = timeout
        self._local = threading.local()

    def _get_session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update({"User-Agent": USER_AGENT})
            self._local.session = session
        return session

    def _request_json(self, url: str, params: dict[str, Any], retries: int = 4) -> dict[str, Any]:
        session = self._get_session()
        for attempt in range(retries):
            _wait_for_cooldown()
            try:
                response = session.get(url, params=params, timeout=self.timeout)
                if response.status_code == 200:
                    return response.json()
                if response.status_code in (429, 502, 503, 504):
                    retry_after = response.headers.get("Retry-After")
                    wait_s = float(retry_after) if retry_after and retry_after.isdigit() else (1.5 * (2**attempt))
                    _trigger_cooldown(wait_s)
                    _wait_for_cooldown()
                    continue
                return {}
            except requests.RequestException:
                time.sleep(1.0 * (attempt + 1))
        return {}

    def _is_valid_image_meta(self, title: str, info: dict[str, Any]) -> bool:
        mime = (info.get("mime") or "").lower()
        if not mime.startswith("image/") or any(ext in mime for ext in ("svg", "tiff", "gif")):
            return False

        width = info.get("width") or 0
        height = info.get("height") or 0
        if width < 640 or height < 400:
            return False

        ratio = width / max(height, 1)
        if ratio < 0.65 or ratio > 3.0:
            return False

        low_title = title.lower()
        if any(kw in low_title for kw in BAD_IMAGE_KEYWORDS):
            return False

        ext = info.get("extmetadata") or {}
        desc = strip_html((ext.get("ImageDescription") or {}).get("value", "")).lower()
        cats = strip_html((ext.get("Categories") or {}).get("value", "")).lower()

        if any(bad in desc for bad in ("locator map", "map of ", "floor plan", "coat of arms", "indian navy")):
            return False
        if any(bad in cats for bad in ("maps of", "locator maps", "black and white photographs")):
            return False
        return True

    def _score_candidate(
        self,
        title: str,
        info: dict[str, Any],
        spot_name: str,
        state_name: str,
        source_weight: float,
    ) -> float:
        score = source_weight
        width = info.get("width") or 0
        height = info.get("height") or 0

        if width >= height:
            score += 3.0
        if width >= 1200:
            score += 1.5

        norm_title = normalize_text(title.replace("File:", ""))
        compact_title = norm_title.replace(" ", "")
        spot_tokens = [t for t in normalize_text(spot_name).split() if len(t) > 2]
        for token in spot_tokens:
            if token in norm_title:
                score += 2.0
        for a, b in zip(spot_tokens, spot_tokens[1:]):
            if f"{a}{b}" in compact_title:
                score += 3.5

        state_low = normalize_text(_short_state_query(state_name))
        region_tokens = ALLOWED_REGION_TOKENS.get(state_name, set())
        if (state_low and state_low in norm_title) or any(tok in norm_title for tok in region_tokens):
            score += 1.5

        # Penalize photos clearly mentioning a different Indian city when not in the spot's state/name.
        allowed_cities = normalize_text(f"{spot_name} {state_name} {' '.join(region_tokens)}")
        for city in CONFLICTING_CITIES:
            if city in norm_title and city not in allowed_cities:
                score -= 6.0

        if OLD_YEAR_RE.search(norm_title) or "vintage" in norm_title:
            score -= 4.5

        if any(kw in norm_title for kw in ("panoram", "sunset", "view", "front", "exterior", "night", "complex", "aerial", "illuminated")):
            score += 1.0
        if any(kw in norm_title for kw in ("idol", "sculpture", "carving", "detail", "details", "folk", "dance", "costume", "abandoned", "checkpoint", "campsite")):
            score -= 2.5
        if any(kw in norm_title for kw in ("hotel", "resort", "rooms")) and not any(kw in normalize_text(spot_name) for kw in ("hotel", "resort")):
            score -= 3.0
        if "station" in norm_title and "station" not in normalize_text(spot_name) and "rail" not in normalize_text(spot_name):
            score -= 2.5

        return score

    def _candidates_from_pages(
        self,
        pages: dict[str, Any],
        spot_name: str,
        state_name: str,
        source_tag: str,
        source_weight: float,
        lead_filename: str | None = None,
    ) -> list[ImageCandidate]:
        candidates: list[ImageCandidate] = []
        for page in pages.values():
            title = page.get("title", "")
            infos = page.get("imageinfo") or []
            if not infos:
                continue
            info = infos[0]
            if not self._is_valid_image_meta(title, info):
                continue

            url = info.get("thumburl") or info.get("url")
            if not url:
                continue

            ext = info.get("extmetadata") or {}
            obj_name = strip_html((ext.get("ObjectName") or {}).get("value", ""))
            desc = strip_html((ext.get("ImageDescription") or {}).get("value", ""))
            lic = strip_html((ext.get("LicenseShortName") or {}).get("value", ""))
            raw_caption = obj_name or desc or title.replace("File:", "").rsplit(".", 1)[0]
            caption = clean_caption(raw_caption, spot_name)

            weight = source_weight
            if lead_filename and title.replace("File:", "").lower() == lead_filename.replace("_", " ").lower():
                weight += 2.0

            score = self._score_candidate(title, info, spot_name, state_name, weight)
            candidates.append(
                ImageCandidate(
                    file_title=title,
                    url=url,
                    width=int(info.get("width") or 0),
                    height=int(info.get("height") or 0),
                    license=lic,
                    caption=caption,
                    source=source_tag,
                    score=score,
                )
            )
        return candidates

    def _fetch_imageinfo(
        self,
        file_titles: list[str],
        spot_name: str,
        state_name: str,
        source_tag: str,
        source_weight: float,
        api_url: str = COMMONS_API,
        lead_filename: str | None = None,
    ) -> list[ImageCandidate]:
        candidates: list[ImageCandidate] = []
        for idx in range(0, len(file_titles), 25):
            batch = file_titles[idx : idx + 25]
            data = self._request_json(
                api_url,
                {
                    "action": "query",
                    "titles": "|".join(batch),
                    "prop": "imageinfo",
                    "iiprop": "url|size|mime|extmetadata",
                    "iiurlwidth": 1280,
                    "format": "json",
                },
            )
            pages = data.get("query", {}).get("pages", {})
            candidates.extend(
                self._candidates_from_pages(
                    pages,
                    spot_name,
                    state_name,
                    source_tag=source_tag,
                    source_weight=source_weight,
                    lead_filename=lead_filename,
                )
            )
        return candidates

    def _find_wikipedia_pages(self, spot) -> list[tuple[str, str]]:
        name = spot.name
        state_name = spot.state.name if spot.state else ""
        state = _short_state_query(state_name)
        core = core_tokens(name)
        spot_norm = normalize_text(name)
        state_norm = normalize_text(state)
        region_tokens = ALLOWED_REGION_TOKENS.get(state_name, set())
        allowed_cities = normalize_text(f"{name} {state_name} {' '.join(region_tokens)}")
        candidates: list[tuple[float, str, str]] = []

        search_data = self._request_json(
            WIKIPEDIA_API,
            {
                "action": "query",
                "list": "search",
                "srsearch": f"{name} {state}".strip(),
                "srlimit": 6,
                "format": "json",
            },
        )
        for idx, item in enumerate(search_data.get("query", {}).get("search", [])):
            title = item["title"]
            low = title.lower()
            if any(bad in low and bad not in spot_norm for bad in BAD_WIKI_TITLE_WORDS):
                continue
            title_norm = normalize_text(title)
            sim = SequenceMatcher(None, spot_norm, title_norm).ratio()
            token_hits = sum(1 for t in core if t in title_norm)
            if (token_hits == 0 and sim < 0.6) or (len(core) >= 2 and token_hits < 2 and sim < 0.55):
                continue
            state_bonus = 0.25 if ((state_norm and state_norm in title_norm) or any(t in title_norm for t in region_tokens)) else 0.0
            city_penalty = -0.8 if any(c in title_norm and c not in allowed_cities for c in CONFLICTING_CITIES) else 0.0
            candidates.append((sim + token_hits * 0.25 + state_bonus + city_penalty + (6 - idx) * 0.04, title, "search"))

        if spot.latitude is not None and spot.longitude is not None:
            geo_data = self._request_json(
                WIKIPEDIA_API,
                {
                    "action": "query",
                    "list": "geosearch",
                    "gscoord": f"{spot.latitude}|{spot.longitude}",
                    "gsradius": 5000,
                    "gslimit": 10,
                    "format": "json",
                },
            )
            for item in geo_data.get("query", {}).get("geosearch", []):
                title = item["title"]
                low = title.lower()
                if any(bad in low and bad not in spot_norm for bad in BAD_WIKI_TITLE_WORDS):
                    continue
                title_norm = normalize_text(title)
                sim = SequenceMatcher(None, spot_norm, title_norm).ratio()
                token_hits = sum(1 for t in core if t in title_norm)
                if (token_hits == 0 and sim < 0.55) or (len(core) >= 2 and token_hits < 2 and sim < 0.55):
                    continue
                dist_bonus = max(0.0, 1.0 - item["dist"] / 5000.0) * 0.35
                candidates.append((sim + token_hits * 0.25 + dist_bonus, title, f"geo({int(item['dist'])}m)"))

        if not candidates:
            return []
        candidates.sort(key=lambda x: x[0], reverse=True)
        seen_titles: set[str] = set()
        ordered: list[tuple[str, str]] = []
        for _, title, how in candidates:
            if title not in seen_titles:
                seen_titles.add(title)
                ordered.append((title, how))
            if len(ordered) >= 3:
                break
        return ordered

    def _get_wikidata_commons_category(self, qid: str | None) -> str | None:
        if not qid:
            return None
        data = self._request_json(
            WIKIDATA_API,
            {
                "action": "wbgetentities",
                "ids": qid,
                "props": "claims|sitelinks",
                "format": "json",
            },
        )
        entity = data.get("entities", {}).get(qid, {})
        p373 = entity.get("claims", {}).get("P373") or []
        if p373:
            val = p373[0].get("mainsnak", {}).get("datavalue", {}).get("value")
            if val:
                return f"Category:{val}"
        sitelink = (entity.get("sitelinks") or {}).get("commonswiki", {}).get("title")
        if sitelink and sitelink.startswith("Category:"):
            return sitelink
        return None

    def find_images(self, spot, limit: int = 5) -> list[ImageCandidate]:
        """Collect up to `limit` ranked image candidates for a TravelSpot."""
        state_name = spot.state.name if spot.state else ""
        state_queries = _state_queries(state_name)
        primary_state = state_queries[0] if state_queries else ""
        seen_files: set[str] = set()
        seen_canonical: set[str] = set()
        pool: list[ImageCandidate] = []

        def add_candidates(items: list[ImageCandidate]) -> None:
            for item in items:
                key = item.file_title.lower()
                canon = _canonical_file_key(item.file_title)
                if key not in seen_files and canon not in seen_canonical:
                    seen_files.add(key)
                    seen_canonical.add(canon)
                    pool.append(item)

        # 1. Wikipedia article (skipping disambiguation pages) + Wikidata Commons Category
        wiki_candidates = self._find_wikipedia_pages(spot)
        commons_cat = None
        for wiki_title, how in wiki_candidates:
            wiki_data = self._request_json(
                WIKIPEDIA_API,
                {
                    "action": "query",
                    "titles": wiki_title,
                    "prop": "pageimages|images|pageprops",
                    "piprop": "original|name",
                    "imlimit": 25,
                    "format": "json",
                },
            )
            pages = list(wiki_data.get("query", {}).get("pages", {}).values())
            if not pages:
                continue
            page = pages[0]
            pageprops = page.get("pageprops") or {}
            if "disambiguation" in pageprops:
                continue

            qid = pageprops.get("wikibase_item")
            commons_cat = self._get_wikidata_commons_category(qid)
            lead = page.get("pageimage")
            im_titles = [im["title"] for im in page.get("images", [])]
            if lead and f"File:{lead}" not in im_titles:
                im_titles.insert(0, f"File:{lead}")
            if im_titles:
                add_candidates(
                    self._fetch_imageinfo(
                        im_titles,
                        spot.name,
                        state_name,
                        source_tag=f"wikipedia:{wiki_title}({how})",
                        source_weight=1.5,
                        api_url=WIKIPEDIA_API,
                        lead_filename=lead,
                    )
                )
            break

        # 2. Wikimedia Commons Category members (single generator round-trip)
        if commons_cat and len(pool) < limit + 8:
            cat_data = self._request_json(
                COMMONS_API,
                {
                    "action": "query",
                    "generator": "categorymembers",
                    "gcmtitle": commons_cat,
                    "gcmtype": "file",
                    "gcmlimit": 25,
                    "prop": "imageinfo",
                    "iiprop": "url|size|mime|extmetadata",
                    "iiurlwidth": 1280,
                    "format": "json",
                },
            )
            pages = cat_data.get("query", {}).get("pages", {})
            if pages:
                add_candidates(
                    self._candidates_from_pages(
                        pages,
                        spot.name,
                        state_name,
                        source_tag=f"commons_cat:{commons_cat}",
                        source_weight=2.0,
                    )
                )

        # 3. Wikimedia Commons Search (single generator round-trip per query)
        if len(pool) < limit + 4:
            search_queries = [f'"{spot.name}" {primary_state}'.strip()]
            for st_q in state_queries:
                search_queries.append(f"{spot.name} {st_q}".strip())
            stripped = _stripped_spot_name(spot.name)
            if stripped:
                search_queries.append(f"{stripped} {primary_state}".strip())
                if len(state_queries) > 1:
                    search_queries.append(f"{stripped} {state_queries[1]}".strip())
            if len(spot.name) >= 5:
                search_queries.append(f"{spot.name} India")

            tried: set[str] = set()
            for query in search_queries:
                if query in tried:
                    continue
                tried.add(query)
                search_data = self._request_json(
                    COMMONS_API,
                    {
                        "action": "query",
                        "generator": "search",
                        "gsrsearch": query,
                        "gsrnamespace": 6,
                        "gsrlimit": 15,
                        "prop": "imageinfo",
                        "iiprop": "url|size|mime|extmetadata",
                        "iiurlwidth": 1280,
                        "format": "json",
                    },
                )
                pages = search_data.get("query", {}).get("pages", {})
                if pages:
                    add_candidates(
                        self._candidates_from_pages(
                            pages,
                            spot.name,
                            state_name,
                            source_tag=f"commons_search:{query}",
                            source_weight=1.0,
                        )
                    )
                if len(pool) >= limit + 6:
                    break

        # 4. Wikimedia Commons GeoSearch (800m -> 2000m -> 5000m, single generator round-trip)
        if len(pool) < limit and spot.latitude is not None and spot.longitude is not None:
            for radius in (800, 2000, 5000):
                geo_data = self._request_json(
                    COMMONS_API,
                    {
                        "action": "query",
                        "generator": "geosearch",
                        "ggscoord": f"{spot.latitude}|{spot.longitude}",
                        "ggsnamespace": 6,
                        "ggsradius": radius,
                        "ggslimit": 20,
                        "prop": "imageinfo",
                        "iiprop": "url|size|mime|extmetadata",
                        "iiurlwidth": 1280,
                        "format": "json",
                    },
                )
                pages = geo_data.get("query", {}).get("pages", {})
                if pages:
                    add_candidates(
                        self._candidates_from_pages(
                            pages,
                            spot.name,
                            state_name,
                            source_tag=f"commons_geo_{radius}m",
                            source_weight=0.5,
                        )
                    )
                if len(pool) >= limit:
                    break

        # 5. Last-resort fallback: bare stripped core name + Openverse API when zero Wikimedia hits exist
        if len(pool) == 0:
            stripped = _stripped_spot_name(spot.name)
            ascii_name = strip_accents(spot.name).strip()
            for bare_q in {q for q in (ascii_name, stripped) if q and len(q) >= 5}:
                search_data = self._request_json(
                    COMMONS_API,
                    {
                        "action": "query",
                        "generator": "search",
                        "gsrsearch": bare_q,
                        "gsrnamespace": 6,
                        "gsrlimit": 12,
                        "prop": "imageinfo",
                        "iiprop": "url|size|mime|extmetadata",
                        "iiurlwidth": 1280,
                        "format": "json",
                    },
                )
                pages = search_data.get("query", {}).get("pages", {})
                if pages:
                    add_candidates(
                        self._candidates_from_pages(
                            pages,
                            spot.name,
                            state_name,
                            source_tag=f"commons_bare:{bare_q}",
                            source_weight=0.25,
                        )
                    )
                if len(pool) >= limit:
                    break

        if len(pool) == 0:
            add_candidates(self._search_openverse(spot, state_name, limit))

        pool.sort(key=lambda item: item.score, reverse=True)
        if self.delay_seconds:
            time.sleep(self.delay_seconds)
        return pool[:limit]

    def _search_openverse(self, spot, state_name: str, limit: int) -> list[ImageCandidate]:
        """Fallback openly-licensed search via Openverse API when Wikimedia returns 0 candidates."""
        short_state = _short_state_query(state_name)
        ascii_name = strip_accents(spot.name).strip()
        stripped = _stripped_spot_name(spot.name)
        results: list[ImageCandidate] = []
        for q in [f"{ascii_name} {short_state}".strip(), f"{stripped} {short_state}".strip() if stripped else ""]:
            if not q:
                continue
            data = self._request_json(
                "https://api.openverse.org/v1/images/",
                {"q": q, "page_size": 10},
                retries=2,
            )
            for item in data.get("results", []):
                url = item.get("url")
                if not url or str(url).lower().endswith(".svg"):
                    continue
                width = int(item.get("width") or 0)
                height = int(item.get("height") or 0)
                if width < 640 or height < 400:
                    continue
                ratio = width / max(height, 1)
                if ratio < 0.65 or ratio > 3.0:
                    continue
                title = item.get("title") or spot.name
                if any(kw in title.lower() for kw in BAD_IMAGE_KEYWORDS):
                    continue
                results.append(
                    ImageCandidate(
                        file_title=f"File:{title}",
                        url=url,
                        width=width,
                        height=height,
                        license=str(item.get("license") or "CC").upper(),
                        caption=clean_caption(title, spot.name),
                        source=f"openverse:{q}",
                        score=self._score_candidate(f"File:{title}", {"width": width, "height": height}, spot.name, state_name, 0.2),
                    )
                )
            if len(results) >= limit:
                break
        return results


class SpotImageDownloader:
    """Downloads, validates, optimizes, and saves TravelSpot images into <state_id>/<travelspot_id>/."""

    def __init__(
        self,
        output_root: Path | str,
        max_width: int = 1280,
        jpeg_quality: int = 86,
        delay_seconds: float = 0.25,
    ) -> None:
        self.output_root = Path(output_root)
        self.max_width = max_width
        self.jpeg_quality = jpeg_quality
        self.delay_seconds = delay_seconds
        self.finder = SpotImageFinder(delay_seconds=delay_seconds)
        self._local = threading.local()

    def _get_session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update({"User-Agent": USER_AGENT})
            self._local.session = session
        return session

    def _download_bytes(self, url: str, retries: int = 4) -> bytes | None:
        session = self._get_session()
        for attempt in range(retries):
            _wait_for_cooldown()
            try:
                response = session.get(url, timeout=25)
                if response.status_code == 200 and len(response.content) >= 5120:
                    return response.content
                if response.status_code in (429, 502, 503, 504):
                    retry_after = response.headers.get("Retry-After")
                    wait_s = float(retry_after) if retry_after and retry_after.isdigit() else (2.0 * (2**attempt))
                    _trigger_cooldown(wait_s)
                    _wait_for_cooldown()
                    continue
                return None
            except requests.RequestException:
                time.sleep(1.5 * (attempt + 1))
        return None

    def _save_clean_jpeg(self, raw_bytes: bytes, dest_path: Path) -> tuple[int, int, int] | None:
        try:
            with Image.open(BytesIO(raw_bytes)) as img:
                img = ImageOps.exif_transpose(img)
                if img.mode not in ("RGB", "L"):
                    img = img.convert("RGB")
                elif img.mode == "L":
                    img = img.convert("RGB")

                width, height = img.size
                if width < 500 or height < 350:
                    return None

                if width > self.max_width:
                    new_height = max(1, int(height * (self.max_width / width)))
                    img = img.resize((self.max_width, new_height), Image.Resampling.LANCZOS)
                    width, height = img.size

                dest_path.parent.mkdir(parents=True, exist_ok=True)
                img.save(dest_path, format="JPEG", quality=self.jpeg_quality, optimize=True)
                return width, height, dest_path.stat().st_size
        except (UnidentifiedImageError, OSError, ValueError):
            return None

    def get_spot_dir(self, spot) -> Path:
        state_folder = str(spot.state_id) if spot.state_id is not None else "unknown_state"
        place_folder = spot.travelspot_id or str(spot.id)
        return self.output_root / state_folder / place_folder

    def download_spot(self, spot, limit: int = 5, overwrite: bool = False) -> dict[str, Any]:
        """Download up to `limit` images for a single TravelSpot into <output_root>/<state_id>/<travelspot_id>/."""
        spot_dir = self.get_spot_dir(spot)
        meta_path = spot_dir / "metadata.json"

        existing_images = sorted(spot_dir.glob("*.jpg"))
        if not overwrite and len(existing_images) >= limit and meta_path.exists():
            return {
                "place_id": spot.id,
                "travelspot_id": spot.travelspot_id,
                "name": spot.name,
                "state_id": spot.state_id,
                "state_name": spot.state.name if spot.state else None,
                "folder": str(spot_dir),
                "downloaded": len(existing_images),
                "skipped": True,
            }

        if overwrite and spot_dir.exists():
            for old_img in spot_dir.glob("*.jpg"):
                old_img.unlink()

        # Request a few extra candidates in case any download fails validation.
        candidates = self.finder.find_images(spot, limit=limit + 3)

        saved_items: list[dict[str, Any]] = []
        position = 1
        for candidate in candidates:
            if len(saved_items) >= limit:
                break

            raw_bytes = self._download_bytes(candidate.url)
            if not raw_bytes:
                continue

            filename = f"{position}.jpg"
            dest_path = spot_dir / filename
            saved_info = self._save_clean_jpeg(raw_bytes, dest_path)
            if not saved_info:
                continue

            width, height, size_bytes = saved_info
            saved_items.append(
                {
                    "filename": filename,
                    "position": position,
                    "is_primary": position == 1,
                    "caption": candidate.caption,
                    "license": candidate.license,
                    "source": candidate.source,
                    "source_url": candidate.url,
                    "file_title": candidate.file_title,
                    "width": width,
                    "height": height,
                    "size_bytes": size_bytes,
                }
            )
            position += 1
            if self.delay_seconds:
                time.sleep(self.delay_seconds)

        spot_dir.mkdir(parents=True, exist_ok=True)
        manifest = {
            "place_id": spot.id,
            "travelspot_id": spot.travelspot_id,
            "name": spot.name,
            "slug": spot.slug,
            "state_id": spot.state_id,
            "state_name": spot.state.name if spot.state else None,
            "folder": os.path.relpath(spot_dir, self.output_root).replace("\\", "/"),
            "image_count": len(saved_items),
            "images": saved_items,
        }
        meta_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

        return {
            "place_id": spot.id,
            "travelspot_id": spot.travelspot_id,
            "name": spot.name,
            "state_id": spot.state_id,
            "state_name": spot.state.name if spot.state else None,
            "folder": str(spot_dir),
            "downloaded": len(saved_items),
            "skipped": False,
            "images": saved_items,
        }
