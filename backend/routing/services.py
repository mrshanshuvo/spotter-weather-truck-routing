"""Geocoding, 3-route OSRM planning, checkpoint ETA sampling, and Open-Meteo weather batching."""

from __future__ import annotations

import hashlib
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
from django.core.cache import cache

from routing.risk import RiskLevel, RouteSummary, classify_checkpoint, rank_routes

EARTH_RADIUS_MILES = 3958.7613
METERS_PER_MILE = 1609.344

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
PHOTON_URL = "https://photon.komoot.io/api/"
OSRM_BASE_URL = "https://router.project-osrm.org/route/v1/driving"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
NWS_POINTS_URL = "https://api.weather.gov/points"
HTTP_HEADERS = {"User-Agent": "SpotterWeatherTruckRouting/1.0 (https://github.com/mrshanshuvo/spotter-weather-truck-routing)"}
WEATHER_BATCH_SIZE = 40
FORECAST_HOURS = 49  # hours 0..48 inclusive relative to departure time
FORECAST_DAYS = 4  # 96h UTC window so 0..48h from departure stays covered


class RoutePlanningError(ValueError):
    """Raised on invalid location inputs or infeasible routing requests."""


class ExternalServiceError(RuntimeError):
    """Raised when an upstream free API (Nominatim, OSRM, Open-Meteo) fails."""


def _cache_key(prefix: str, raw: str) -> str:
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]
    return f"swr:{prefix}:{digest}"


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * EARTH_RADIUS_MILES * math.asin(min(1.0, math.sqrt(a)))


def geocode_place(query: str) -> dict[str, Any]:
    """Resolve a place name (or 'lat, lon') to {lat, lon, display_name}."""
    cleaned = (query or "").strip()
    if not cleaned:
        raise RoutePlanningError("Origin and destination are required.")

    coord_match = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$", cleaned)
    if coord_match:
        lat, lon = float(coord_match.group(1)), float(coord_match.group(2))
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise RoutePlanningError(f"Coordinates out of range: {cleaned}")
        return {"lat": lat, "lon": lon, "display_name": f"{lat:.4f}, {lon:.4f}"}

    key = _cache_key("geo", cleaned.lower())
    cached = cache.get(key)
    if cached is not None:
        return cached

    result: dict[str, Any] | None = None
    last_exc: Exception | None = None

    # Primary: Nominatim
    try:
        resp = requests.get(
            NOMINATIM_URL,
            params={"q": cleaned, "format": "jsonv2", "limit": 1},
            headers=HTTP_HEADERS,
            timeout=10,
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload:
            item = payload[0]
            result = {
                "lat": float(item["lat"]),
                "lon": float(item["lon"]),
                "display_name": item.get("display_name", cleaned),
            }
        else:
            raise RoutePlanningError(f"Could not find location: '{cleaned}'")
    except RoutePlanningError:
        raise
    except (requests.RequestException, ValueError) as exc:
        last_exc = exc

    # Fallback: Photon (Komoot) — free no-key OSM geocoder, handles cloud IPs that Nominatim challenges
    if result is None:
        try:
            resp = requests.get(
                PHOTON_URL,
                params={"q": cleaned, "limit": 1},
                headers=HTTP_HEADERS,
                timeout=10,
            )
            resp.raise_for_status()
            payload = resp.json()
            features = payload.get("features") or []
            if not features:
                raise RoutePlanningError(f"Could not find location: '{cleaned}'")
            feat = features[0]
            lon, lat = feat["geometry"]["coordinates"][:2]
            props = feat.get("properties") or {}
            parts = [p for p in (props.get("name"), props.get("state"), props.get("country")) if p]
            result = {
                "lat": float(lat),
                "lon": float(lon),
                "display_name": ", ".join(parts) if parts else cleaned,
            }
        except RoutePlanningError:
            raise
        except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
            raise ExternalServiceError(
                f"Geocoding service error for '{cleaned}': {last_exc or exc}"
            ) from exc

    cache.set(key, result, timeout=86400)
    return result


def _osrm_request(coords: list[tuple[float, float]], alternatives: int | bool = False) -> list[dict[str, Any]]:
    coord_str = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in coords)
    params: dict[str, Any] = {
        "overview": "full",
        "geometries": "geojson",
        "alternatives": "3" if alternatives == 3 else ("true" if alternatives else "false"),
    }
    try:
        resp = requests.get(f"{OSRM_BASE_URL}/{coord_str}", params=params, headers=HTTP_HEADERS, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        raise ExternalServiceError(f"OSRM routing service error: {exc}") from exc

    if data.get("code") != "Ok" or not data.get("routes"):
        raise RoutePlanningError("No drivable route found between the specified locations.")
    return data["routes"]


def _offset_waypoint(
    origin: dict[str, Any],
    dest: dict[str, Any],
    fraction: float,
    perp_scale: float,
) -> tuple[float, float]:
    """Compute a perpendicular offset waypoint between origin and destination."""
    dlat = dest["lat"] - origin["lat"]
    dlon = dest["lon"] - origin["lon"]
    mid_lat = origin["lat"] + dlat * fraction
    mid_lon = origin["lon"] + dlon * fraction
    # Scale perpendicular offset cleanly (capped for safety on short trips)
    norm = math.hypot(dlat, dlon) or 1.0
    offset = min(max(norm * perp_scale, 0.12), 1.8)
    perp_lat = (-dlon / norm) * offset
    perp_lon = (dlat / norm) * offset
    return (
        max(-85.0, min(85.0, mid_lat + perp_lat)),
        max(-179.9, min(179.9, mid_lon + perp_lon)),
    )


def _route_signature(route: dict[str, Any]) -> tuple[int, int]:
    return (int(round(route["distance"] / 1000.0)), int(round(route["duration"] / 60.0)))


def fetch_three_routes(origin: dict[str, Any], dest: dict[str, Any]) -> list[dict[str, Any]]:
    """Fetch up to 3 distinct route options from OSRM, using waypoint fallbacks if < 3 returned."""
    key = _cache_key(
        "osrm3",
        f"{origin['lat']:.4f},{origin['lon']:.4f}:{dest['lat']:.4f},{dest['lon']:.4f}",
    )
    cached = cache.get(key)
    if cached is not None:
        return cached

    primary_routes = _osrm_request(
        [(origin["lat"], origin["lon"]), (dest["lat"], dest["lon"])],
        alternatives=3,
    )
    chosen: list[dict[str, Any]] = []
    seen_sigs: set[tuple[int, int]] = set()

    for idx, r in enumerate(primary_routes):
        sig = _route_signature(r)
        if sig not in seen_sigs:
            seen_sigs.add(sig)
            chosen.append({"raw": r, "source": "osrm_primary" if idx == 0 else "osrm_alternative"})
        if len(chosen) == 3:
            break

    # Deterministic perpendicular midpoint fallbacks if OSRM returns < 3 alternatives
    fallback_specs = [(0.5, 0.22), (0.5, -0.22), (0.35, 0.30), (0.65, -0.30)]
    for frac, scale in fallback_specs:
        if len(chosen) >= 3:
            break
        wp = _offset_waypoint(origin, dest, frac, scale)
        try:
            alt_routes = _osrm_request([(origin["lat"], origin["lon"]), wp, (dest["lat"], dest["lon"])], alternatives=False)
            cand = alt_routes[0]
            sig = _route_signature(cand)
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                chosen.append({"raw": cand, "source": "osrm_waypoint_fallback"})
        except (ExternalServiceError, RoutePlanningError):
            continue

    cache.set(key, chosen, timeout=1800)
    return chosen


def sample_checkpoints(
    coords_lonlat: list[list[float]],
    total_distance_miles: float,
    total_duration_minutes: float,
    spacing_miles: int,
    departure_dt: datetime,
) -> list[dict[str, Any]]:
    """Sample checkpoint coordinates every `spacing_miles` with proportional ETAs."""
    if not coords_lonlat:
        return []
    if spacing_miles not in (10, 25, 50):
        raise RoutePlanningError("Checkpoint spacing must be 10, 25, or 50 miles.")

    # Convert to (lat, lon) and compute cumulative haversine distances
    pts = [(float(c[1]), float(c[0])) for c in coords_lonlat]
    cum = [0.0]
    for i in range(1, len(pts)):
        cum.append(cum[-1] + haversine_miles(pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1]))
    raw_total = cum[-1] or 1.0
    scale = (total_distance_miles / raw_total) if total_distance_miles > 0 else 1.0

    # Target mile markers: 0, spacing, 2*spacing, ..., total_distance_miles
    targets = [0.0]
    d = float(spacing_miles)
    while d < total_distance_miles - 0.5:
        targets.append(d)
        d += spacing_miles
    if total_distance_miles > 0.0:
        targets.append(total_distance_miles)

    checkpoints: list[dict[str, Any]] = []
    seg_idx = 0
    for target_mile in targets:
        raw_target = target_mile / scale if scale > 0 else 0.0
        while seg_idx < len(cum) - 2 and cum[seg_idx + 1] < raw_target:
            seg_idx += 1
        d0, d1 = cum[seg_idx], cum[seg_idx + 1] if seg_idx + 1 < len(cum) else cum[seg_idx]
        t = ((raw_target - d0) / (d1 - d0)) if d1 > d0 else 0.0
        t = max(0.0, min(1.0, t))
        p0 = pts[seg_idx]
        p1 = pts[seg_idx + 1] if seg_idx + 1 < len(pts) else p0
        lat = p0[0] + (p1[0] - p0[0]) * t
        lon = p0[1] + (p1[1] - p0[1]) * t

        frac = (target_mile / total_distance_miles) if total_distance_miles > 0 else 0.0
        eta_minutes = total_duration_minutes * frac
        eta_dt = departure_dt + timedelta(minutes=eta_minutes)

        checkpoints.append(
            {
                "lat": round(lat, 5),
                "lon": round(lon, 5),
                "mile": round(target_mile, 2),
                "eta_minutes": round(eta_minutes, 1),
                "eta_iso": eta_dt.isoformat(),
            }
        )
    return checkpoints


def _coord_dedup_key(lat: float, lon: float) -> tuple[float, float]:
    """Deduplicate only genuinely identical checkpoint sampling locations (~11 m precision)."""
    return (round(lat, 4), round(lon, 4))


def _parse_iso_duration_hours(dur: str) -> int:
    match = re.match(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?)?", dur or "")
    if not match:
        return 1
    days = int(match.group(1) or 0)
    hours = int(match.group(2) or 0)
    return max(1, days * 24 + hours)


def _expand_nws_series(values: list[dict[str, Any]], *, is_rate_total: bool, scale: float) -> dict[str, float]:
    buckets: dict[str, float] = {}
    for entry in values or []:
        raw_time = entry.get("validTime") or ""
        val = entry.get("value")
        if "/" not in raw_time or val is None:
            continue
        ts_str, dur_str = raw_time.split("/", 1)
        try:
            dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            continue
        hours = _parse_iso_duration_hours(dur_str)
        hourly_val = (float(val) / hours if is_rate_total else float(val)) * scale
        for h in range(hours):
            iso_key = (dt + timedelta(hours=h)).strftime("%Y-%m-%dT%H:00")
            buckets[iso_key] = hourly_val
    return buckets


def _fetch_nws_point_hourly(lat: float, lon: float) -> dict[str, Any]:
    """Fetch real hourly wind/rain/snow from US NWS (api.weather.gov) as a free fallback for Open-Meteo 429s."""
    pt_key = _cache_key("nws_grid_url", f"{lat:.2f},{lon:.2f}")
    grid_url = cache.get(pt_key)
    if not grid_url:
        try:
            resp = requests.get(f"{NWS_POINTS_URL}/{lat:.4f},{lon:.4f}", headers=HTTP_HEADERS, timeout=12)
            resp.raise_for_status()
            grid_url = resp.json()["properties"]["forecastGridData"]
            cache.set(pt_key, grid_url, timeout=86400)
        except (requests.RequestException, KeyError, ValueError) as exc:
            raise ExternalServiceError(f"NWS points lookup error for ({lat:.4f}, {lon:.4f}): {exc}") from exc

    grid_key = _cache_key("nws_grid_data", grid_url)
    cached_series = cache.get(grid_key)
    if cached_series is not None:
        return cached_series

    try:
        resp = requests.get(grid_url, headers=HTTP_HEADERS, timeout=15)
        resp.raise_for_status()
        props = resp.json()["properties"]
    except (requests.RequestException, KeyError, ValueError) as exc:
        raise ExternalServiceError(f"NWS forecastGridData error for ({lat:.4f}, {lon:.4f}): {exc}") from exc

    wind_map = _expand_nws_series((props.get("windSpeed") or {}).get("values") or [], is_rate_total=False, scale=0.621371)
    rain_map = _expand_nws_series((props.get("quantitativePrecipitation") or {}).get("values") or [], is_rate_total=True, scale=0.0393701)
    snow_map = _expand_nws_series((props.get("snowfallAmount") or {}).get("values") or [], is_rate_total=True, scale=0.0393701)

    now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    # Cover from today 00:00 UTC through +4 days (matches Open-Meteo forecast_days=4)
    start_utc = now_utc.replace(hour=0)
    times = [(start_utc + timedelta(hours=h)).strftime("%Y-%m-%dT%H:00") for h in range(FORECAST_DAYS * 24)]
    if not wind_map:
        raise ExternalServiceError(f"Incomplete NWS hourly forecast returned for ({lat:.4f}, {lon:.4f}).")

    parsed = {
        "times": times,
        "wind_mph": [wind_map.get(t, 0.0) for t in times],
        "rain_in_hr": [rain_map.get(t, 0.0) for t in times],
        "snow_in_hr": [snow_map.get(t, 0.0) for t in times],
    }
    cache.set(grid_key, parsed, timeout=1800)
    return parsed


def fetch_open_meteo_hourly(points: list[tuple[float, float]]) -> list[dict[str, Any]]:
    """Fetch 0..48h+ hourly wind (mph), rain (in/hr), snow (in/hr) for EVERY (lat, lon) point.

    Batches Open-Meteo requests in chunks of WEATHER_BATCH_SIZE and deduplicates identical coordinates.
    Falls back to real US NWS (api.weather.gov) gridpoint forecasts if Open-Meteo returns 429 Too Many Requests.
    Raises ExternalServiceError if any upstream request fails or returns incomplete data.
    """
    if not points:
        return []

    results: list[dict[str, Any] | None] = [None] * len(points)
    # Group request indices by exact rounded location (4 decimals ~ 11 meters)
    key_to_indices: dict[tuple[float, float], list[int]] = {}
    for i, (lat, lon) in enumerate(points):
        dk = _coord_dedup_key(lat, lon)
        key_to_indices.setdefault(dk, []).append(i)

    missing: list[tuple[tuple[float, float], float, float, str]] = []
    for dk, idxs in key_to_indices.items():
        lat, lon = dk
        ck = _cache_key("wx", f"{lat:.4f},{lon:.4f}")
        hit = cache.get(ck)
        if hit is not None:
            for idx in idxs:
                results[idx] = hit
        else:
            missing.append((dk, lat, lon, ck))

    use_nws_fallback = False
    for start in range(0, len(missing), WEATHER_BATCH_SIZE):
        chunk = missing[start : start + WEATHER_BATCH_SIZE]
        if not use_nws_fallback:
            lats = ",".join(f"{lat:.4f}" for _, lat, _, _ in chunk)
            lons = ",".join(f"{lon:.4f}" for _, _, lon, _ in chunk)
            try:
                resp = requests.get(
                    OPEN_METEO_URL,
                    params={
                        "latitude": lats,
                        "longitude": lons,
                        "hourly": "wind_speed_10m,rain,snowfall",
                        "wind_speed_unit": "mph",
                        "precipitation_unit": "inch",
                        "forecast_days": FORECAST_DAYS,
                        "timezone": "UTC",
                    },
                    headers=HTTP_HEADERS,
                    timeout=20,
                )
                if resp.status_code == 429:
                    use_nws_fallback = True
                else:
                    resp.raise_for_status()
                    payload = resp.json()
                    items = payload if isinstance(payload, list) else [payload]
                    if len(items) != len(chunk):
                        raise ExternalServiceError(
                            f"Open-Meteo returned {len(items)} forecast items for {len(chunk)} requested coordinates."
                        )
                    for (dk, lat, lon, ck), item in zip(chunk, items):
                        hourly = item.get("hourly") or {}
                        times = list(hourly.get("time") or [])
                        winds = list(hourly.get("wind_speed_10m") or [])
                        rains = list(hourly.get("rain") or [])
                        snows = list(hourly.get("snowfall") or [])
                        if not times or len(winds) < len(times) or len(rains) < len(times) or len(snows) < len(times):
                            raise ExternalServiceError(
                                f"Incomplete hourly weather forecast returned for ({lat:.4f}, {lon:.4f})."
                            )
                        parsed = {
                            "times": times,
                            "wind_mph": [float(v) if v is not None else 0.0 for v in winds],
                            "rain_in_hr": [float(v) if v is not None else 0.0 for v in rains],
                            "snow_in_hr": [float(v) if v is not None else 0.0 for v in snows],
                        }
                        cache.set(ck, parsed, timeout=1800)
                        for idx in key_to_indices[dk]:
                            results[idx] = parsed
                    continue
            except requests.RequestException as exc:
                raise ExternalServiceError(f"Open-Meteo weather API error: {exc}") from exc

        # Fallback: US NWS (api.weather.gov) fetched concurrently with gridpoint caching
        def _load(entry: tuple[tuple[float, float], float, float, str]) -> tuple[tuple[float, float], str, dict[str, Any]]:
            dk_i, lat_i, lon_i, ck_i = entry
            return dk_i, ck_i, _fetch_nws_point_hourly(lat_i, lon_i)

        with ThreadPoolExecutor(max_workers=6) as pool:
            for dk_i, ck_i, parsed_i in pool.map(_load, chunk):
                cache.set(ck_i, parsed_i, timeout=1800)
                for idx in key_to_indices[dk_i]:
                    results[idx] = parsed_i

    if any(r is None for r in results):
        raise ExternalServiceError("One or more checkpoint weather forecasts could not be retrieved.")
    return results  # type: ignore[return-value]


def _slice_series_from_departure(series: dict[str, Any], departure_dt: datetime) -> dict[str, Any]:
    """Align an Open-Meteo hourly series so index 0 is the departure UTC hour (0..48h window)."""
    times = series.get("times") or []
    winds = series.get("wind_mph") or []
    rains = series.get("rain_in_hr") or []
    snows = series.get("snow_in_hr") or []
    if not times:
        return {"times": [], "wind_mph": [], "rain_in_hr": [], "snow_in_hr": []}

    target_iso = departure_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00")
    if target_iso in times:
        start = times.index(target_iso)
    else:
        start = 0
    end = start + FORECAST_HOURS
    return {
        "times": times[start:end],
        "wind_mph": winds[start:end],
        "rain_in_hr": rains[start:end],
        "snow_in_hr": snows[start:end],
    }


def _weather_at_hour(series: dict[str, Any], hour_offset: int) -> dict[str, float]:
    n = len(series.get("wind_mph", []))
    if n == 0:
        return {"wind_mph": 0.0, "rain_in_hr": 0.0, "snow_in_hr": 0.0}
    idx = max(0, min(n - 1, int(round(hour_offset))))
    return {
        "wind_mph": series["wind_mph"][idx],
        "rain_in_hr": series["rain_in_hr"][idx],
        "snow_in_hr": series["snow_in_hr"][idx],
    }


def _hour_index_for_eta(series: dict[str, Any], eta_dt: datetime, fallback_hours: float) -> int:
    times = series.get("times") or []
    if not times:
        return max(0, min(FORECAST_HOURS - 1, int(round(fallback_hours))))
    target_iso = eta_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00")
    if target_iso in times:
        return times.index(target_iso)
    return max(0, min(len(times) - 1, int(round(fallback_hours))))


def _downsample_coords(coords_lonlat: list[list[float]], max_pts: int = 350) -> list[list[float]]:
    if len(coords_lonlat) <= max_pts:
        return [[round(float(c[1]), 5), round(float(c[0]), 5)] for c in coords_lonlat]
    step = (len(coords_lonlat) - 1) / float(max_pts - 1)
    idxs = sorted({int(round(i * step)) for i in range(max_pts)})
    return [[round(float(coords_lonlat[i][1]), 5), round(float(coords_lonlat[i][0]), 5)] for i in idxs]


def plan_weather_routes(
    origin_query: str,
    destination_query: str,
    departure_dt: datetime,
    load_weight_lb: float,
    spacing_miles: int,
) -> dict[str, Any]:
    """End-to-end weather-aware route planning & deterministic recommendation."""
    if departure_dt.tzinfo is None:
        departure_dt = departure_dt.replace(tzinfo=timezone.utc)

    origin = geocode_place(origin_query)
    dest = geocode_place(destination_query)
    route_entries = fetch_three_routes(origin, dest)

    # Sample checkpoints for each route & collect representative weather query points
    prepared: list[dict[str, Any]] = []
    weather_query_pts: list[tuple[float, float]] = []
    route_wx_map: list[list[int]] = []

    for i, entry in enumerate(route_entries):
        raw = entry["raw"]
        dist_mi = float(raw["distance"]) / METERS_PER_MILE
        dur_min = float(raw["duration"]) / 60.0
        coords_lonlat = raw["geometry"]["coordinates"]
        cps = sample_checkpoints(coords_lonlat, dist_mi, dur_min, spacing_miles, departure_dt)

        # Request actual weather data for EVERY checkpoint location (no cap / no neighbor interpolation)
        global_idxs: list[int] = []
        for cp in cps:
            global_idxs.append(len(weather_query_pts))
            weather_query_pts.append((cp["lat"], cp["lon"]))

        route_wx_map.append(global_idxs)
        prepared.append(
            {
                "route_id": f"route-{i + 1}",
                "name": f"Route {i + 1}",
                "source": entry["source"],
                "distance_miles": round(dist_mi, 1),
                "duration_minutes": round(dur_min, 1),
                "polyline": _downsample_coords(coords_lonlat),
                "checkpoints": cps,
            }
        )

    all_wx = [_slice_series_from_departure(s, departure_dt) for s in fetch_open_meteo_hourly(weather_query_pts)]
    forecast_times = next((s["times"] for s in all_wx if s.get("times")), [])

    routes_out: list[dict[str, Any]] = []
    summaries: list[RouteSummary] = []

    for r_i, info in enumerate(prepared):
        cps = info["checkpoints"]
        g_idxs = route_wx_map[r_i]
        sampled_series = [all_wx[g] for g in g_idxs]

        # Build per-route hourly table aligned to departure time (1 actual Open-Meteo series per checkpoint)
        weather_series_payload = [
            {
                "wind_mph": [round(v, 1) for v in s["wind_mph"]],
                "rain_in_hr": [round(v, 2) for v in s["rain_in_hr"]],
                "snow_in_hr": [round(v, 2) for v in s["snow_in_hr"]],
            }
            for s in sampled_series
        ]

        # Evaluate EVERY checkpoint with its OWN actual Open-Meteo series at its ETA
        miles_by_level = {lvl: 0.0 for lvl in RiskLevel}
        risk_scores: list[int] = []
        enriched_cps: list[dict[str, Any]] = []

        for c_i, cp in enumerate(cps):
            series = sampled_series[c_i]
            eta_dt = datetime.fromisoformat(cp["eta_iso"])
            h_idx = _hour_index_for_eta(series, eta_dt, cp["eta_minutes"] / 60.0)
            wx = _weather_at_hour(series, h_idx)

            level, reasons = classify_checkpoint(
                wx["wind_mph"], wx["rain_in_hr"], wx["snow_in_hr"], load_weight_lb
            )
            risk_scores.append(int(level))

            if c_i < len(cps) - 1:
                seg_mi = max(0.0, cps[c_i + 1]["mile"] - cp["mile"])
                miles_by_level[level] += seg_mi

            enriched_cps.append(
                {
                    **cp,
                    "weather": {
                        "wind_mph": round(wx["wind_mph"], 1),
                        "rain_in_hr": round(wx["rain_in_hr"], 2),
                        "snow_in_hr": round(wx["snow_in_hr"], 2),
                    },
                    "risk_level": int(level),
                    "risk_label": level.label,
                    "reasons": reasons,
                    "eta_hour_offset": h_idx,
                    "hourly_idx": c_i,
                    "is_weather_sampled": True,
                }
            )

        avg_risk = (sum(risk_scores) / len(risk_scores)) if risk_scores else 0.0
        max_level = RiskLevel(max(risk_scores)) if risk_scores else RiskLevel.LOW

        summaries.append(
            RouteSummary(
                route_id=info["route_id"],
                no_travel_miles=miles_by_level[RiskLevel.NO_TRAVEL],
                severe_miles=miles_by_level[RiskLevel.SEVERE],
                high_miles=miles_by_level[RiskLevel.HIGH],
                average_risk=avg_risk,
                duration_minutes=info["duration_minutes"],
            )
        )

        routes_out.append(
            {
                "route_id": info["route_id"],
                "name": info["name"],
                "source": info["source"],
                "distance_miles": info["distance_miles"],
                "duration_minutes": info["duration_minutes"],
                "polyline": info["polyline"],
                "risk_summary": {
                    "max_risk_level": int(max_level),
                    "max_risk_label": max_level.label,
                    "average_risk": round(avg_risk, 3),
                    "no_travel_miles": round(miles_by_level[RiskLevel.NO_TRAVEL], 1),
                    "severe_miles": round(miles_by_level[RiskLevel.SEVERE], 1),
                    "high_miles": round(miles_by_level[RiskLevel.HIGH], 1),
                    "moderate_miles": round(miles_by_level[RiskLevel.MODERATE], 1),
                    "low_miles": round(miles_by_level[RiskLevel.LOW], 1),
                },
                "checkpoint_count": len(enriched_cps),
                "weather_sampled_points": len(sampled_series),
                "weather_series": weather_series_payload,
                "checkpoints": enriched_cps,
            }
        )

    ranked = rank_routes(summaries)
    rank_map = {s.route_id: idx + 1 for idx, s in enumerate(ranked)}
    best_id = ranked[0].route_id if ranked else None

    for r in routes_out:
        r["rank"] = rank_map.get(r["route_id"], 99)
        r["recommended"] = r["route_id"] == best_id
        if r["recommended"]:
            rs = r["risk_summary"]
            nt_note = f", {rs['no_travel_miles']} No-Travel mi" if rs["no_travel_miles"] > 0 else ""
            r["recommendation_reason"] = (
                f"Best per PDF rules ({rs['severe_miles']} Severe mi, "
                f"{rs['high_miles']} High mi, avg {rs['average_risk']:.2f}, "
                f"{r['duration_minutes']:.0f} min{nt_note})."
            )

    routes_out.sort(key=lambda x: x["rank"])

    return {
        "origin": origin,
        "destination": dest,
        "departure_time": departure_dt.isoformat(),
        "load_weight_lb": load_weight_lb,
        "spacing_miles": spacing_miles,
        "forecast_hours": FORECAST_HOURS,
        "forecast_times": forecast_times,
        "recommended_route_id": best_id,
        "routes": routes_out,
    }
