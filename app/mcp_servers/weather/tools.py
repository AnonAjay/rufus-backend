"""
Weather API & MCP Tools Implementation for Rufus.
Uses free Open-Meteo Geocoding + Forecast APIs (zero API keys required) with IP city fallback.
"""
from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)

_WMO_CODES: dict[int, str] = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Freezing drizzle",
    57: "Heavy freezing drizzle",
    61: "Light rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Freezing rain",
    67: "Heavy freezing rain",
    71: "Light snow",
    73: "Moderate snow",
    75: "Heavy snow",
    77: "Snow grains",
    80: "Light rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with hail",
    99: "Severe thunderstorm with hail",
}


def _http_get_json(url: str, timeout: float = 8.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Rufus-Companion/1.0"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _resolve_coordinates(location: str) -> tuple[float, float, str] | None:
    clean = (location or "").strip()
    if clean:
        encoded = urllib.parse.quote(clean)
        geo = _http_get_json(
            f"https://geocoding-api.open-meteo.com/v1/search?name={encoded}&count=1&language=en&format=json"
        )
        results = geo.get("results") or []
        if not results:
            return None
        top = results[0]
        name = str(top.get("name") or clean)
        country = str(top.get("country") or "")
        label = f"{name}, {country}" if country and country.lower() not in name.lower() else name
        return float(top["latitude"]), float(top["longitude"]), label

    # Fallback: approximate city from public IP when location is omitted
    try:
        ip_info = _http_get_json("https://ipapi.co/json/", timeout=5.0)
        lat = ip_info.get("latitude")
        lon = ip_info.get("longitude")
        if lat is not None and lon is not None:
            city = str(ip_info.get("city") or "").strip()
            country = str(ip_info.get("country_name") or "").strip()
            label = ", ".join(p for p in (city, country) if p) or "Current Location"
            return float(lat), float(lon), label
    except Exception as exc:
        logger.debug("IP geolocation fallback failed: %s", exc)
    return None


def get_weather(location: str = "", days: int = 1) -> str:
    """Fetch current weather conditions and daily forecast via Open-Meteo."""
    forecast_days = max(1, min(5, int(days or 1)))
    try:
        coords = _resolve_coordinates(location)
    except Exception as exc:
        return f"Could not look up weather location '{location}': {exc}"

    if coords is None:
        if (location or "").strip():
            return f"Could not find location '{location.strip()}'. Try specifying a city name."
        return "Could not auto-detect your city. Please specify a city name, e.g., 'weather in Delhi'."

    lat, lon, place_label = coords
    url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat:.4f}&longitude={lon:.4f}"
        "&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m"
        "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"
        f"&forecast_days={forecast_days}&timezone=auto"
    )
    try:
        data = _http_get_json(url, timeout=8.0)
    except Exception as exc:
        return f"Weather API request failed for {place_label}: {exc}"

    cur = data.get("current") or {}
    temp = cur.get("temperature_2m")
    feels = cur.get("apparent_temperature")
    hum = cur.get("relative_humidity_2m")
    wind = cur.get("wind_speed_10m")
    code = int(cur.get("weather_code", -1))
    cond = _WMO_CODES.get(code, "Clear")

    summary = (
        f"Weather in {place_label}: {cond}, {temp}°C"
        + (f" (feels like {feels}°C)" if feels is not None else "")
        + (f", humidity {hum}%" if hum is not None else "")
        + (f", wind {wind} km/h." if wind is not None else ".")
    )

    daily = data.get("daily") or {}
    dates = daily.get("time") or []
    t_max = daily.get("temperature_2m_max") or []
    t_min = daily.get("temperature_2m_min") or []
    d_code = daily.get("weather_code") or []
    rain_p = daily.get("precipitation_probability_max") or []

    if forecast_days > 1 and dates:
        lines = [summary, "Forecast:"]
        for i, d_str in enumerate(dates[:forecast_days]):
            dc = _WMO_CODES.get(int(d_code[i]), "Mixed") if i < len(d_code) else "Mixed"
            lo = t_min[i] if i < len(t_min) else "?"
            hi = t_max[i] if i < len(t_max) else "?"
            rp = f", {rain_p[i]}% precip" if i < len(rain_p) and rain_p[i] is not None else ""
            lines.append(f"- {d_str}: {dc}, {lo}°C to {hi}°C{rp}")
        return "\n".join(lines)

    if dates and t_max and t_min:
        rp = f", {rain_p[0]}% rain chance" if rain_p and rain_p[0] is not None else ""
        return f"{summary} Today's range: {t_min[0]}°C to {t_max[0]}°C{rp}."
    return summary
