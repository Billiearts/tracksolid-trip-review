"""
services/devices.py — shared device list + lookup.

One fetch of jimi.user.device.list is cached for 5 minutes and reused by
both the Flask app and the CLI.

Pagination: the first call mirrors the original minimal request (target
only). If the response advertises a total larger than the batch, we page.
If the API rejects page/page_size, we log and accept the single page.

Truck classification (regular / operational / ambiguous) is used by the
live fleet feature to hide non-corridor trucks from the map.

get_devices_cached_only() is the fast path for endpoints that need a
response now — it returns the cached snapshot or None and never triggers
a Tracksolid call.
"""
from __future__ import annotations

import logging
import re
import time

from jimi import api_call, USER_ID


log = logging.getLogger(__name__)


_devices_cache: dict = {"data": None, "expires_at": 0.0}
_DEVICES_TTL_SECONDS = 300
_PAGE_SIZE = 500
_MAX_PAGES = 50


_REGULAR_TRUCK_RE = re.compile(
    r"^\s*(?:GT|GN|GR|GE|GC)\s*\d{3,5}\s*-\s*\d{2}\s*$",
    re.IGNORECASE,
)

_OPERATIONAL_KEYWORDS = (
    "canteen",
    "service van",
    "bowser",
    "crane",
    "tow truck",
    "tdi",
    "hlge",
    "bogoso",
    "mining",
)


def _extract_batch_and_total(response: dict) -> tuple[list[dict], int | None]:
    result = response.get("result")
    if result is None:
        result = response.get("data")

    if isinstance(result, list):
        return result, None

    if isinstance(result, dict):
        batch = result.get("list")
        if batch is None:
            batch = result.get("items")
        if batch is None:
            batch = result.get("data")
        if batch is None:
            batch = []
        total = result.get("total")
        if total is None:
            total = result.get("count")
        try:
            total = int(total) if total is not None else None
        except (TypeError, ValueError):
            total = None
        return list(batch), total

    return [], None


def _fetch_page(page: int) -> tuple[list[dict], int | None]:
    if page == 1:
        response = api_call("jimi.user.device.list", {"target": USER_ID})
        return _extract_batch_and_total(response)

    try:
        response = api_call("jimi.user.device.list", {
            "target":    USER_ID,
            "page":      page,
            "page_size": _PAGE_SIZE,
        })
    except Exception as exc:
        log.warning("paged call rejected (%s); accepting first page only", exc)
        return [], None
    return _extract_batch_and_total(response)


def _fetch_all_devices() -> list[dict]:
    all_devices: list[dict] = []
    page = 1
    while page <= _MAX_PAGES:
        batch, total = _fetch_page(page)
        if not batch:
            break
        all_devices.extend(batch)

        if total is None:
            break
        if len(all_devices) >= total:
            break
        if len(batch) < _PAGE_SIZE:
            break
        page += 1

    log.info("device list fetched: %d device(s) across %d page(s)",
             len(all_devices), page)
    return all_devices


def get_devices() -> list[dict]:
    """Return the raw device list, cached for 5 minutes.

    Never returns None. May block on a cold cache.
    """
    now = time.time()
    if _devices_cache["data"] is not None and now < _devices_cache["expires_at"]:
        return _devices_cache["data"]

    devices = _fetch_all_devices()
    _devices_cache["data"] = devices
    _devices_cache["expires_at"] = now + _DEVICES_TTL_SECONDS
    return devices


def get_devices_cached_only() -> list[dict] | None:
    """Return the device list only if the cache is warm, else None.

    Never triggers a Tracksolid call. Use from endpoints that must
    respond quickly and can degrade to a smaller fallback when the
    device list isn't available yet.
    """
    now = time.time()
    if _devices_cache["data"] is not None and now < _devices_cache["expires_at"]:
        return _devices_cache["data"]
    return None


def classify_device(device_name: str) -> str:
    """Return 'regular', 'operational', or 'ambiguous' for a truck name."""
    name = (device_name or "").strip()
    if not name:
        return "operational"
    lower = name.lower()
    for kw in _OPERATIONAL_KEYWORDS:
        if kw in lower:
            return "operational"
    if _REGULAR_TRUCK_RE.match(name):
        return "regular"
    return "ambiguous"


def find_device(query: str) -> dict | None:
    """Resolve a query to a single device."""
    devices = get_devices()
    q = query.strip().lower()
    if not q:
        return None

    if q.isdigit() and len(q) >= 10:
        for d in devices:
            if d.get("imei") == query.strip():
                return d
        return None

    matches = [d for d in devices if q in (d.get("deviceName") or "").lower()]
    return matches[0] if len(matches) == 1 else None


def resolve_device(query: str) -> tuple[dict | None, list[dict]]:
    devices = get_devices()
    q = query.strip().lower()
    if not q:
        return None, []

    if q.isdigit() and len(q) >= 10:
        for d in devices:
            if d.get("imei") == query.strip():
                return d, [d]
        return None, []

    matches = [d for d in devices if q in (d.get("deviceName") or "").lower()]
    if len(matches) == 1:
        return matches[0], matches
    return None, matches


# ---------------------------------------------------------------------------
# Cached IMEI → device index
# ---------------------------------------------------------------------------
# The old `lookup_device` did a linear scan over `get_devices()` per call
# — that's O(n) per call, and worse: it called `get_devices()` which
# *blocks on a Tracksolid device-list fetch* when the cache is cold.
# The docstring said "does not trigger a Tracksolid call" but the code
# didn't match — so any page that did `lookup_device(imei)` in a loop
# (like `blueprints/incidents.py:_open_and_held_assignments`) blocked
# the whole request on the first cold-cache call.
#
# Two fixes:
#   1. Use `get_devices_cached_only()` (never triggers a network fetch).
#      If the cache is cold → return None; the caller falls back to its
#      own truck_id/imei fallback.
#   2. Build a cached `{imei: device}` index lazily so lookups are O(1),
#      not O(n). Indexed on the current `_devices_cache["data"]` object
#      identity so a device-list refresh invalidates it automatically.

_devices_by_imei_cache: dict = {"data_ref": None, "index": None}


def _devices_by_imei() -> dict[str, dict] | None:
    """Build (once per fetch) a {imei: device} index, or None if the
    device cache is cold."""
    devices = get_devices_cached_only()
    if not devices:
        return None
    if _devices_by_imei_cache["data_ref"] is devices:
        return _devices_by_imei_cache["index"]
    idx = {
        (d.get("imei") or ""): d
        for d in devices
        if d.get("imei")
    }
    _devices_by_imei_cache["data_ref"] = devices
    _devices_by_imei_cache["index"] = idx
    return idx


def lookup_device(imei: str) -> dict | None:
    """Exact-IMEI lookup against the cached device list.

    Does NOT trigger a Tracksolid call. Returns the raw device dict or
    None (the caller is expected to fall back to its own truck_id /
    imei when this returns None — e.g. `blueprints/incidents` uses the
    assignment's `truck_id` field).
    """
    imei = (imei or "").strip()
    if not imei:
        return None
    idx = _devices_by_imei()
    if idx is None:
        return None
    return idx.get(imei)