import time

import httpx


ARCHIVE_LOCATIONS_URL = "https://nfu-digital-archive.zheforge.com/api/locations"
LOCATION_CACHE_SECONDS = 5 * 60
_locations_cache: list[dict] = []
_locations_cache_until = 0.0


def merge_footprint_locations(history: list[dict], locations: list[dict]) -> list[dict]:
    normalized = []
    for location in locations:
        try:
            title = str(location.get("title") or "").strip()
            latitude = float(location.get("latitude"))
            longitude = float(location.get("longitude"))
        except (TypeError, ValueError):
            continue
        if title and 23.45 <= latitude <= 23.85 and 120.1 <= longitude <= 120.75:
            normalized.append((title, latitude, longitude))

    result = []
    for item in history:
        row = {key: value for key, value in item.items() if key != "_recognition_text"}
        if row.get("history_type") != "image_recognition":
            result.append(row)
            continue
        haystack = " ".join(
            str(value or "")
            for value in (row.get("location_name"), item.get("_recognition_text"))
        )
        match = next(
            (
                location
                for location in sorted(normalized, key=lambda value: len(value[0]), reverse=True)
                if location[0] in haystack or haystack.strip() == location[0]
            ),
            None,
        )
        if match:
            row.update(location_name=match[0], latitude=match[1], longitude=match[2])
        result.append(row)
    return result


async def enrich_footprint_locations(history: list[dict]) -> list[dict]:
    global _locations_cache, _locations_cache_until
    now = time.monotonic()
    if now >= _locations_cache_until:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(ARCHIVE_LOCATIONS_URL)
                response.raise_for_status()
            locations = response.json().get("locations", [])
            if isinstance(locations, list):
                _locations_cache = locations
                _locations_cache_until = now + LOCATION_CACHE_SECONDS
        except Exception as error:
            print(f"[LIFF] 讀取足跡座標失敗，使用既有快取: {error}")
    return merge_footprint_locations(history, _locations_cache)
