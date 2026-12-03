"""获取 Open-Meteo 天气与空气质量，并分别维护可降级的缓存。"""

import asyncio
from bisect import bisect_right
from datetime import datetime
import logging
from math import cos, hypot, radians
from time import monotonic
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Request
import httpx

from .config import WeatherConfig
from .monitor import utc_now


logger = logging.getLogger(__name__)
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
AIR_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
GEOCODING_GET_URL = "https://geocoding-api.open-meteo.com/v1/get"
FRESH_SECONDS = 20 * 60
RETRY_SECONDS = 60


async def search_locations(client, query, language, count):
    response = await asyncio.wait_for(client.get(
        GEOCODING_URL, params={"name": query, "count": count, "language": language, "format": "json"}, timeout=5,
    ), timeout=6)
    response.raise_for_status()
    document = response.json()
    rows = document.get("results", []) if isinstance(document, dict) and not document.get("error") else None
    if not isinstance(rows, list):
        raise ValueError("invalid location data")
    return [row for row in rows[:count] if isinstance(row, dict)]


async def location_by_id(client, location_id, language):
    response = await asyncio.wait_for(client.get(
        GEOCODING_GET_URL, params={"id": location_id, "language": language}, timeout=5,
    ), timeout=6)
    response.raise_for_status()
    document = response.json()
    if not isinstance(document, dict) or document.get("error"):
        raise ValueError("invalid location data")
    return document


def nearest_location(rows, latitude, longitude):
    """The nearest row within ~25 km, so places sharing a name stay apart."""
    scale = cos(radians(latitude))
    matches = []
    for row in rows:
        lat, lon = row.get("latitude"), row.get("longitude")
        if type(lat) in (int, float) and -90 <= lat <= 90 and type(lon) in (int, float) and -180 <= lon <= 180:
            distance = hypot(lat - latitude, ((lon - longitude + 180) % 360 - 180) * scale)
            if distance <= 0.25:
                matches.append((distance, id(row), row))
    return min(matches)[2] if matches else None


def english_location(rows, latitude, longitude):
    # Only nearby matches qualify when several places share a name. Longitude
    # degrees get closer together toward the poles.
    scale = cos(radians(latitude))
    matches = []
    for row in rows:
        name, lat, lon = row.get("name"), row.get("latitude"), row.get("longitude")
        if not (isinstance(name, str) and 0 < len(name.strip()) <= 100 and
                type(lat) in (int, float) and -90 <= lat <= 90 and
                type(lon) in (int, float) and -180 <= lon <= 180):
            continue
        longitude_gap = (lon - longitude + 180) % 360 - 180
        distance = hypot(lat - latitude, longitude_gap * scale)
        if distance <= 0.25:
            matches.append((distance, name.strip()))
    return min(matches)[1] if matches else None


class Feed:
    def __init__(self):
        self.data: dict | None = None
        self.updated_at: str | None = None
        self.status = "unavailable"
        self.next_call = 0.0
        self.lock = asyncio.Lock()

    async def read(self, fetch):
        if monotonic() >= self.next_call:
            async with self.lock:
                if monotonic() >= self.next_call:
                    try:
                        self.data = await asyncio.wait_for(fetch(), timeout=7)
                        self.updated_at = utc_now()
                        self.status = "live"
                        self.next_call = monotonic() + FRESH_SECONDS
                    except (httpx.HTTPError, asyncio.TimeoutError, KeyError, ValueError, TypeError, OverflowError) as error:
                        logger.info("天气上游暂不可用（%s）", type(error).__name__)
                        self.status = "stale" if self.data is not None else "unavailable"
                        self.next_call = monotonic() + RETRY_SECONDS
        return {"status": self.status, "updated_at": self.updated_at, "data": self.data}


def normalize_forecast(raw: dict) -> dict:
    current, hours, days = raw["current"], raw["hourly"], raw["daily"]
    tz = raw["timezone"] or "UTC"
    try:
        zone = ZoneInfo(tz)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")
        tz = "UTC"
    observed = current["time"]
    today = datetime.fromtimestamp(observed, zone).date().isoformat()
    # 以当地预报的整点为准，也适用于半小时时区和夏令时切换。
    times = hours["time"]
    index = bisect_right(times, observed) - 1
    start = times[index] if index >= 0 else next(iter(times), observed)
    end = start + 24 * 3600
    probabilities = dict(zip(times, hours.get("precipitation_probability", ())))
    precipitation = probabilities.get(times[index]) if index >= 0 else None
    hourly = [{"time": at, "temperature_c": temperature, "precipitation_percent": probabilities.get(at)}
              for at, temperature in zip(times, hours["temperature_2m"]) if start <= at < end]
    sunrises = dict(zip(days["time"], days.get("sunrise", ())))
    sunsets = dict(zip(days["time"], days.get("sunset", ())))
    daily = [
        {"date": datetime.fromtimestamp(at, zone).date().isoformat(), "code": code, "high_c": high, "low_c": low,
         "sunrise": sunrises.get(at), "sunset": sunsets.get(at)}
        for at, code, high, low in zip(days["time"], days["weather_code"], days["temperature_2m_max"], days["temperature_2m_min"])
    ][:7]
    today_values = next((item for item in daily if item["date"] == today), {})
    return {
        "timezone": tz, "hourly": hourly, "hourly_start": start, "hourly_end": end, "daily": daily,
        "current": {
            "time": observed, "temperature_c": current.get("temperature_2m"), "code": current.get("weather_code"),
            "feels_like_c": current.get("apparent_temperature"), "humidity_percent": current.get("relative_humidity_2m"),
            "wind_kmh": current.get("wind_speed_10m"), "precipitation_percent": precipitation,
            "uv_index": current.get("uv_index"),
            "high_c": today_values.get("high_c"), "low_c": today_values.get("low_c"),
            "sunrise": today_values.get("sunrise"), "sunset": today_values.get("sunset"),
        },
    }


class Weather:
    def __init__(self, config: WeatherConfig):
        self.config = config
        self.forecast = Feed()
        self.air = Feed()
        self.city_name_en = config.city_name_en
        self.english_lookup: asyncio.Task | None = None

    async def resolve_english_name(self, client):
        try:
            # Open-Meteo only matches a name in its own language: search the stored
            # (usually Chinese) name, then read the matched place's English name by id.
            rows = await search_locations(client, self.config.city_name, "zh", 20)
            # Prefer the place whose name is exactly the stored name: "多伦多" must not
            # resolve to the nearer "多伦多华埠" (Chinatown) when saved coordinates are downtown.
            stored = self.config.city_name.strip()
            exact = [row for row in rows if isinstance(row.get("name"), str) and row["name"].strip() == stored]
            match = (nearest_location(exact, self.config.latitude, self.config.longitude)
                     or nearest_location(rows, self.config.latitude, self.config.longitude))
            if match is not None and isinstance(match.get("id"), int):
                place = await location_by_id(client, match["id"], "en")
                self.city_name_en = english_location([place], self.config.latitude, self.config.longitude)
            else:
                rows = await search_locations(client, self.config.city_name, "en", 20)
                self.city_name_en = english_location(rows, self.config.latitude, self.config.longitude)
        except (httpx.HTTPError, asyncio.TimeoutError, ValueError, RuntimeError):
            logger.info("天气城市英文名暂不可用")

    async def summary(self, client: httpx.AsyncClient):
        if self.city_name_en is None and self.english_lookup is None:
            self.english_lookup = asyncio.create_task(self.resolve_english_name(client))
        params = {"latitude": self.config.latitude, "longitude": self.config.longitude, "timeformat": "unixtime", "timezone": "auto"}

        async def forecast():
            response = await client.get(FORECAST_URL, params={
                **params, "forecast_days": 7,
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m,uv_index",
                "hourly": "temperature_2m,precipitation_probability",
                "daily": "temperature_2m_max,temperature_2m_min,weather_code,sunrise,sunset",
            })
            response.raise_for_status()
            return normalize_forecast(response.json())

        async def air():
            response = await client.get(AIR_URL, params={**params, "current": "us_aqi"})
            response.raise_for_status()
            data = response.json()["current"]
            return {"time": data["time"], "us_aqi": data["us_aqi"]}

        weather, quality = await asyncio.gather(self.forecast.read(forecast), self.air.read(air))
        return {"city_name": self.config.city_name, "city_name_en": self.city_name_en or self.config.city_name,
                **weather, "air_quality": quality}


def weather_router(weather: Weather) -> APIRouter:
    router = APIRouter(prefix="/api/weather", tags=["weather"])

    @router.get("")
    async def summary(request: Request):
        return await weather.summary(request.app.state.external_client)

    return router
