"""
services/hospital_finder.py
=======================================================================
Find orthopedic / bone-care facilities near a location in India.

Data comes from OpenStreetMap through two free public services that
need no API key:

  - Nominatim  turns a PIN code or place name into coordinates
  - Overpass   lists the hospitals, clinics and doctors around a point

Both are shared community infrastructure with fair-use policies, so this
module identifies itself with a User-Agent, spaces out Nominatim calls
to at most one per second, and caches every answer (see
app/db/lookup_cache.py).

OpenStreetMap is volunteer-maintained: coverage and phone numbers vary
by area. Missing fields are returned as None / [] and the UI says
"not available" rather than guessing.
=======================================================================
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Any

import httpx

from app.config import osm_user_agent
from app.db import lookup_cache

logger = logging.getLogger("osteoai.hospitals")

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"

# Public Overpass instances (checked 2026-12-05). The former first entry,
# overpass.openstreetmap.fr, now answers 403 to everyone outside its
# whitelist and was removed. These shared servers are often busy, so
# requests are "hedged": the first instance is asked; if it has not
# answered within OVERPASS_HEDGE_S (or has failed), the next one is asked
# too, and the first good answer wins. A healthy first instance therefore
# still receives a single query.
OVERPASS_URLS = (
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass-api.de/api/interpreter",
)
OVERPASS_HEDGE_S = 10            # wait this long before also asking the next instance
OVERPASS_TIMEOUT_S = 40          # per request (the query itself is capped at 25 s)
OVERPASS_BUDGET_S = 30           # then fall back (last good list, else Nominatim)
OVERPASS_DOWN_PAUSE_S = 60       # after a full failure, fail fast for this long

# Rough bounding box of India. The feature is India-only for now, and
# this also rejects obviously wrong coordinates early.
INDIA_BOUNDS = {"lat": (6.0, 37.5), "lng": (68.0, 97.5)}

RADIUS_STEPS_KM = (5, 10, 25, 50)
MIN_RESULTS = 3
MAX_RESULTS = 60
MAX_SPECIALISTS = 30

GEOCODE_TTL = 30 * 24 * 3600
NEARBY_TTL = 12 * 3600
# Last good answer per area, served only when every Overpass instance is
# down: hospitals rarely move, and an older list beats an error message.
NEARBY_STALE_TTL = 30 * 24 * 3600
# Lists built from the Nominatim fallback are kept briefly, so Overpass
# (more complete) is tried again soon.
NEARBY_FALLBACK_TTL = 3600
NOMINATIM_FALLBACK_TERMS = ("hospital", "clinic")

_PIN_PATTERN = re.compile(r"^[1-9][0-9]{5}$")

# Name hints for orthopedic / bone care. Word boundaries stop "hip"
# matching inside unrelated words.
_ORTHO_NAME = re.compile(
    r"\b(ortho\w*|bone|bones|joint|joints|spine|spinal|fracture|trauma|"
    r"arthro\w*|knee|hip|asthi|sports\s+injury)\b|अस्थि|हड्डी|हाड",
    re.IGNORECASE,
)

_ORTHO_SPECIALITY = re.compile(r"ortho|trauma|bone|spine", re.IGNORECASE)

# A hospital named for a different single specialty is not what a bone
# or joint problem needs, so it is left out of the list.
_OTHER_SPECIALTY_NAME = re.compile(
    r"\b(eye|netralaya|dental|dentist|cardiac|cardio\w*|heart|maternity|"
    r"women|womens|ladies|child|children|pediatric|paediatric|ent|ear|"
    r"cancer|oncology|kidney|nephro\w*|urolog\w*|ivf|fertility|skin|"
    r"derma\w*|psychiatr\w*|mental|veterinary|animal|ayurved\w*|"
    r"homeo\w*|diabet\w*|chest|liver|gastro\w*|neuro\w*|"
    r"mother|maternal|nursing\s+home\s+for\s+women)\b",
    re.IGNORECASE,
)

_GENERAL_SPECIALITY = re.compile(r"general|multi|internal|emergency", re.IGNORECASE)


class LocationNotFound(LookupError):
    """The PIN code or place could not be resolved to coordinates."""


class OutsideServiceArea(ValueError):
    """The coordinates are outside India."""


class UpstreamUnavailable(RuntimeError):
    """A free OpenStreetMap service did not answer."""


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------


def is_valid_pincode(value: str) -> bool:
    return bool(_PIN_PATTERN.match(value))


def check_in_india(lat: float, lng: float) -> None:
    lat_lo, lat_hi = INDIA_BOUNDS["lat"]
    lng_lo, lng_hi = INDIA_BOUNDS["lng"]

    if not (lat_lo <= lat <= lat_hi and lng_lo <= lng <= lng_hi):
        raise OutsideServiceArea(
            "Hospital search is currently available in India only."
        )


def _distance_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance (haversine)."""

    radius = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)

    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2

    return 2 * radius * math.asin(math.sqrt(a))


def _client(timeout: float) -> httpx.Client:
    return httpx.Client(
        timeout=timeout,
        headers={"User-Agent": osm_user_agent(), "Accept-Language": "en"},
    )


# ---------------------------------------------------------------------
# Geocoding (Nominatim)
# ---------------------------------------------------------------------

_nominatim_lock = threading.Lock()
_nominatim_last_call = 0.0


def _nominatim_search(params: dict[str, str]) -> list[dict[str, Any]]:
    """One Nominatim request, serialised and spaced to its 1 req/s rule."""

    global _nominatim_last_call

    with _nominatim_lock:
        wait = 1.1 - (time.monotonic() - _nominatim_last_call)

        if wait > 0:
            time.sleep(wait)

        try:
            with _client(10) as client:
                response = client.get(
                    NOMINATIM_URL,
                    params={
                        "format": "jsonv2",
                        "countrycodes": "in",
                        "addressdetails": "1",
                        "limit": "1",
                        **params,  # callers may override, e.g. the limit
                    },
                )
                response.raise_for_status()
                return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Nominatim request failed: %s", exc)
            raise UpstreamUnavailable("The location service is not responding.") from exc
        finally:
            _nominatim_last_call = time.monotonic()


def _short_label(hit: dict[str, Any]) -> str:
    address = hit.get("address") or {}

    parts = [
        address.get("suburb")
        or address.get("village")
        or address.get("town")
        or address.get("city_district"),
        address.get("city")
        or address.get("town")
        or address.get("county")
        or address.get("state_district"),
        address.get("state"),
    ]

    seen: list[str] = []

    for part in parts:
        if part and part not in seen:
            seen.append(part)

    return ", ".join(seen) or str(hit.get("display_name", "")).split(",")[0]


def geocode(pincode: str | None = None, query: str | None = None) -> dict[str, Any]:
    """Resolve a PIN code (preferred) or place name to coordinates."""

    if pincode:
        key = f"geo:pin:{pincode}"
        cached = lookup_cache.get(key)

        if cached:
            return cached

        hits = _nominatim_search({"postalcode": pincode})

        if not hits:
            hits = _nominatim_search({"q": f"{pincode}, India"})

        # Nominatim falls back to fuzzy matches for unknown codes; only
        # accept a place that really carries this PIN code.
        hits = [
            hit
            for hit in hits
            if re.sub(r"\s", "", str((hit.get("address") or {}).get("postcode", "")))
            == pincode
        ]
    else:
        text = (query or "").strip().lower()
        key = f"geo:q:{text}"
        cached = lookup_cache.get(key)

        if cached:
            return cached

        hits = _nominatim_search({"q": text})

    if not hits:
        raise LocationNotFound(
            "We could not find that PIN code or place in India."
            if not query
            else "We could not find that place in India."
        )

    hit = hits[0]
    point = {
        "lat": float(hit["lat"]),
        "lng": float(hit["lon"]),
        "label": _short_label(hit),
    }

    check_in_india(point["lat"], point["lng"])
    lookup_cache.put(key, point, GEOCODE_TTL)

    return point


# ---------------------------------------------------------------------
# Hospital search (Overpass)
# ---------------------------------------------------------------------


def _overpass_query(lat: float, lng: float, radius_m: int) -> str:
    around = f"(around:{radius_m},{lat:.6f},{lng:.6f})"

    return (
        "[out:json][timeout:25];("
        f'nwr["amenity"~"^(hospital|clinic|doctors)$"]{around};'
        f'nwr["healthcare"~"^(hospital|clinic|doctor)$"]{around};'
        ");out center tags 1500;"
    )


_overpass_down_until = 0.0


def _overpass_fetch(url: str, query: str, timeout: float) -> list[dict[str, Any]]:
    with _client(timeout) as client:
        response = client.post(url, data={"data": query})
        response.raise_for_status()
        body = response.json()

    # Overpass can answer 200 with an error remark instead of data (for
    # example a query timeout); treat that as a failure of this instance.
    remark = str(body.get("remark") or "")
    if not body.get("elements") and re.search(r"error|timeout|timed out", remark, re.I):
        raise ValueError(f"Overpass remark: {remark[:120]}")

    return body.get("elements", [])


def _overpass(query: str) -> list[dict[str, Any]]:
    global _overpass_down_until

    # Every instance just failed: answer at once (cached list or a clear
    # message) instead of making each radius step wait out the budget.
    if time.monotonic() < _overpass_down_until:
        raise UpstreamUnavailable(
            "The hospital data service is busy right now. Please try again shortly."
        )

    last_error: Exception | None = None
    deadline = time.monotonic() + OVERPASS_BUDGET_S
    pool = ThreadPoolExecutor(max_workers=len(OVERPASS_URLS), thread_name_prefix="overpass")
    pending: dict[Future, str] = {}
    next_index = 0
    next_start = time.monotonic()

    try:
        while True:
            now = time.monotonic()

            if now >= deadline:
                break

            # Ask the next instance when its turn has come, or at once when
            # nothing is in flight any more (every earlier one failed).
            if next_index < len(OVERPASS_URLS) and (now >= next_start or not pending):
                url = OVERPASS_URLS[next_index]
                timeout = min(OVERPASS_TIMEOUT_S, deadline - now)
                pending[pool.submit(_overpass_fetch, url, query, timeout)] = url
                next_index += 1
                next_start = now + OVERPASS_HEDGE_S
                continue

            if not pending:
                break

            until = deadline if next_index >= len(OVERPASS_URLS) else min(deadline, next_start)
            done, _ = wait(pending, timeout=max(until - now, 0.05), return_when=FIRST_COMPLETED)

            for future in done:
                url = pending.pop(future)

                try:
                    return future.result()
                except (httpx.HTTPError, ValueError) as exc:
                    logger.warning("Overpass mirror %s failed: %s", url, exc)
                    last_error = exc
    finally:
        # Do not wait for slower instances still answering; their results
        # are simply discarded.
        pool.shutdown(wait=False, cancel_futures=True)

    if last_error is None and pending:
        logger.warning("Overpass: no instance answered within %s s", OVERPASS_BUDGET_S)

    _overpass_down_until = time.monotonic() + OVERPASS_DOWN_PAUSE_S
    raise UpstreamUnavailable(
        "The hospital data service is busy right now. Please try again shortly."
    ) from last_error


def _tag(tags: dict[str, str], *names: str) -> str | None:
    for name in names:
        value = (tags.get(name) or "").strip()

        if value:
            return value

    return None


def _phones(tags: dict[str, str]) -> list[str]:
    numbers: list[str] = []

    for name in ("phone", "contact:phone", "mobile", "contact:mobile"):
        raw = tags.get(name)

        if not raw:
            continue

        for piece in re.split(r"[;,/]", raw):
            piece = piece.strip()

            if sum(ch.isdigit() for ch in piece) >= 6 and piece not in numbers:
                numbers.append(piece)

    return numbers


def _address(tags: dict[str, str]) -> str | None:
    full = _tag(tags, "addr:full")

    if full:
        return full

    street_line = " ".join(
        part
        for part in (_tag(tags, "addr:housenumber"), _tag(tags, "addr:street"))
        if part
    )

    parts = [
        street_line or None,
        _tag(tags, "addr:suburb", "addr:neighbourhood", "addr:place"),
        _tag(tags, "addr:city", "addr:town", "addr:village", "addr:district"),
        _tag(tags, "addr:state"),
        _tag(tags, "addr:postcode"),
    ]

    text = ", ".join(part for part in parts if part)

    return text or None


def _website(tags: dict[str, str]) -> str | None:
    url = _tag(tags, "website", "contact:website", "url")

    if not url:
        return None

    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url

    return url


def _is_specialist(tags: dict[str, str]) -> bool:
    speciality = _tag(
        tags, "healthcare:speciality", "healthcare:specialty", "speciality"
    )

    if speciality and _ORTHO_SPECIALITY.search(speciality):
        return True

    name = " ".join(filter(None, (tags.get("name"), tags.get("name:en"))))

    return bool(_ORTHO_NAME.search(name))


def _is_other_specialty(tags: dict[str, str]) -> bool:
    speciality = _tag(
        tags, "healthcare:speciality", "healthcare:specialty", "speciality"
    )

    if speciality and not _GENERAL_SPECIALITY.search(speciality):
        return True

    name = " ".join(filter(None, (tags.get("name"), tags.get("name:en"))))

    return bool(_OTHER_SPECIALTY_NAME.search(name))


def _category(tags: dict[str, str]) -> str | None:
    kind = tags.get("amenity") or tags.get("healthcare")

    if kind == "hospital":
        return "hospital"

    if kind == "clinic":
        return "clinic"

    if kind in {"doctors", "doctor"}:
        return "doctor"

    return None


def _to_hospital(
    element: dict[str, Any], origin_lat: float, origin_lng: float
) -> dict[str, Any] | None:
    tags = element.get("tags") or {}
    name = _tag(tags, "name", "name:en")
    category = _category(tags)

    if not name or not category:
        return None

    center = element.get("center") or element
    lat, lng = center.get("lat"), center.get("lon")

    if lat is None or lng is None:
        return None

    specialist = _is_specialist(tags)

    # Hospitals are kept even without an orthopedic hint, because most
    # have an orthopedic department. Clinics and private practices are
    # only relevant when they say they do orthopedics.
    if category != "hospital" and not specialist:
        return None

    if category == "hospital" and not specialist and _is_other_specialty(tags):
        return None

    return {
        "id": f"{element['type']}/{element['id']}",
        "name": name,
        "category": category,
        "specialist": specialist,
        "lat": lat,
        "lng": lng,
        "distance_km": round(_distance_km(origin_lat, origin_lng, lat, lng), 1),
        "address": _address(tags),
        "phones": _phones(tags),
        "website": _website(tags),
        "email": _tag(tags, "email", "contact:email"),
        "opening_hours": _tag(tags, "opening_hours"),
        "emergency": tags.get("emergency") == "yes",
    }


def _nominatim_elements(lat: float, lng: float, radius_km: int) -> list[dict[str, Any]]:
    """
    Fallback source when Overpass is unavailable: Nominatim's hospital and
    clinic search inside the search box, converted to Overpass-style
    elements so the normal filtering applies. Less complete than Overpass
    (at most 50 places per term), but fast and reliable.
    """

    dlat = radius_km / 111.0
    dlng = radius_km / (111.0 * max(math.cos(math.radians(lat)), 0.01))
    box = f"{lng - dlng:.5f},{lat + dlat:.5f},{lng + dlng:.5f},{lat - dlat:.5f}"
    elements: list[dict[str, Any]] = []

    for term in NOMINATIM_FALLBACK_TERMS:
        hits = _nominatim_search(
            {"q": f"[{term}]", "viewbox": box, "bounded": "1", "limit": "50", "extratags": "1"}
        )

        for hit in hits:
            if hit.get("category") not in ("amenity", "healthcare"):
                continue

            address = hit.get("address") or {}
            tags = {key: str(value) for key, value in (hit.get("extratags") or {}).items()}
            tags[hit["category"]] = str(hit.get("type") or "")
            tags["name"] = str(hit.get("name") or "")
            for tag, field in (
                ("addr:housenumber", "house_number"),
                ("addr:street", "road"),
                ("addr:suburb", "suburb"),
                ("addr:neighbourhood", "neighbourhood"),
                ("addr:city", "city"),
                ("addr:town", "town"),
                ("addr:village", "village"),
                ("addr:state", "state"),
                ("addr:postcode", "postcode"),
            ):
                if address.get(field):
                    tags.setdefault(tag, str(address[field]))

            try:
                point = {"lat": float(hit["lat"]), "lon": float(hit["lon"])}
            except (KeyError, TypeError, ValueError):
                continue

            if _distance_km(lat, lng, point["lat"], point["lon"]) > radius_km:
                continue

            elements.append(
                {"type": str(hit.get("osm_type") or "node"), "id": hit.get("osm_id"), **point, "tags": tags}
            )

    return elements


def _search_radius(lat: float, lng: float, radius_km: int) -> list[dict[str, Any]]:
    key = f"nearby:{lat:.3f}:{lng:.3f}:{radius_km}"
    cached = lookup_cache.get(key)

    if cached is not None:
        return cached

    ttl, source = NEARBY_TTL, "overpass"

    try:
        elements = _overpass(_overpass_query(lat, lng, radius_km * 1000))
    except UpstreamUnavailable:
        stale = lookup_cache.get(f"stale-{key}")

        if stale is not None:
            logger.warning("Overpass unavailable; serving last good list for %s", key)
            return stale

        logger.warning("Overpass unavailable; using the Nominatim fallback for %s", key)
        elements = _nominatim_elements(lat, lng, radius_km)  # raises UpstreamUnavailable too
        ttl, source = NEARBY_FALLBACK_TTL, "nominatim"

    seen: set[str] = set()
    found: list[dict[str, Any]] = []

    for element in elements:
        hospital = _to_hospital(element, lat, lng)

        if hospital is None or hospital["id"] in seen:
            continue

        seen.add(hospital["id"])
        found.append(hospital)

    found.sort(key=lambda item: item["distance_km"])

    # Keep every nearby specialist, then fill the rest with the nearest
    # general hospitals, so a dense city's many hospitals cannot push
    # the orthopedic ones out of the list.
    specialists = [item for item in found if item["specialist"]][:MAX_SPECIALISTS]
    general = [item for item in found if not item["specialist"]]
    found = sorted(
        specialists + general[: MAX_RESULTS - len(specialists)],
        key=lambda item: item["distance_km"],
    )

    lookup_cache.put(key, found, ttl)

    if source == "overpass":
        lookup_cache.put(f"stale-{key}", found, NEARBY_STALE_TTL)

    return found


def find_nearby(lat: float, lng: float, radius_km: int = 10) -> dict[str, Any]:
    """
    Search outward from the requested radius until enough facilities are
    found. Returns the results plus the radius actually used.
    """

    check_in_india(lat, lng)

    steps = [step for step in RADIUS_STEPS_KM if step >= radius_km] or [
        RADIUS_STEPS_KM[-1]
    ]

    results: list[dict[str, Any]] = []
    used = steps[0]

    for index, step in enumerate(steps):
        try:
            step_results = _search_radius(lat, lng, step)
        except UpstreamUnavailable:
            # Widening failed: keep what the smaller radius already found
            # rather than replacing a short list with an error.
            if index and results:
                break
            raise

        used, results = step, step_results

        if len(results) >= MIN_RESULTS:
            break

    return {
        "radius_km": used,
        "widened": used > steps[0],
        "results": results,
    }
